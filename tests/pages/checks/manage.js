// 项目管理抽屉（manage）、主机队列搬/移除登记与可用算力（reg）、归档与恢复（archive）检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, R, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, ovSrc, ovHtml, OV, OVE, OVS, RR, RRE, OVU, NOW, H, mkCtx, run, fire, ovCtx, el, side, drw, page, OWNER_ME, accCtx, O, P} = ctx;

  /* ---------- 项目的「管理」抽屉（#93） ---------- */
  // 只取抽屉（项目页的正文是 iframe，#view 里留着上一个路由的内容）
  t("manage", "路由：#/p/<id>/manage 是项目页加抽屉（同一页、换抽屉不记历史），id 里的 / 照样认；关掉回到项目页", () => {
    const r = run(O, 'route("#/p/a%2Fb/manage")'); ok(r.kind === "p" && r.id === "a/b" && r.drw.k === "proj" && r.drw.id === "a/b", JSON.stringify(r));
    ok(run(O, 'route("#/p/a%2Fb").drw') === undefined, "没有 /manage 的不开抽屉");
    ok(run(O, 'samePage(route("#/p/proj-a"), route("#/p/proj-a/manage"))'), "开抽屉该算同一页");
    page(O, "#/p/proj-a/manage"); ok(run(O, "DKEY") === "proj:proj-a", "抽屉没开：" + run(O, "DKEY"));
    run(O, "SAVED = history.replaceState; history.replaceState = (s, t, h) => { location.hash = h; }; closeDrw(); history.replaceState = SAVED");
    ok(O.location.hash === "#/p/proj-a", "关掉没回到项目页：" + O.location.hash);
    page(O, "#/p/proj-a"); ok(!run(O, "DKEY"), "回到项目页抽屉没收");
  });
  t("manage", "顶栏：项目页有「管理」（只在看板服务上），别的页没有", () => {
    has(page(O, "#/p/proj-a"), 'data-drw="#/p/proj-a/manage"', "项目页顶栏");
    ok(!page(O, "#/").includes("/manage"), "总览不该有「管理」");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)");
    ok(!el(F, "top").innerHTML.includes("/manage"), "file:// 打开的离线页不该有「管理」");
  });
  t("manage", "主机与队列：每台主机一行（清单数按状态分），逐条折在「展开 N 条」里只读，项目页收起的不列；已归还的灰显、标没读到；没登记的单列“只显示”", () => {
    const b = drw(O, "#/p/proj-b/manage"), sec = b.slice(b.indexOf("主机与队列"), b.indexOf("<b>调度</b>"));
    const starts = [...sec.matchAll(/<div class="rg( rg-off)?">/g)].map(m => m.index);       // 每台主机一组
    const grp = h => { const k = sec.indexOf(`data-h="${h}"`), i = starts.filter(x => x < k).pop(); return k < 0 ? "" : sec.slice(i, starts.find(x => x > k)); };
    // srv-a：jobs/b.txt 车道 2 在跑（占位任务）、限定卡 0；jobs/bd.txt 空满 2 天已休眠，项目页已收起（quiet）：数进“跑完”，展开里不列并标含已休眠
    const a = grp("srv-a");
    has(a, 'href="#/host-drw/srv-a"'); has(a, 'data-drw="#/host-drw/srv-a"'); has(a, "2 条清单"); has(a, "1 在跑"); has(a, "1 跑完"); has(a, "展开 1 条"); has(a, "<b>车道 2</b>"); has(a, "限定卡 0");
    has(a, "另有 1 条已收起，不列（含 1 条已休眠）"); ok(!a.includes("jobs/bd.txt"), "项目页收起的清单不该列出");
    has(tips(a), "其中 1 条空满 2 天已自动休眠：worker 只检查清单文件是否变动，不读状态目录", "休眠登记提示（quiet 的 sleeping，#164）");
    ok(/<details class="dfold rg-q"><summary/.test(a), "逐条清单该折起来");
    // srv-b（借来的，短名“借 OWNER”）：jobs/b2.txt 在跑、jobs/b4.txt 刚登记（下一轮采集后显示）；停法 file:STOP
    const bb = grp("srv-b");
    has(bb, ">借 OWNER</a>"); has(bb, "下一轮采集后显示"); has(bb, "暂停时写停止文件 STOP"); has(bb, "1 在跑");
    ok(sec.indexOf('data-h="srv-b"') < sec.indexOf('data-h="srv-old2"'), "在用的该排在已归还的前面");
    // srv-old2 已归还、这轮没读到：灰显、写读的时刻；车道取项目快照（还有 3 个没跑 → 在等）；限定卡与登记时刻
    const o2 = grp("srv-old2");
    has(o2, 'class="rg rg-off"'); has(o2, "已归还 " + run(O, `ts(${NOW - 30 * H})`)); has(o2, "这轮没读到，用的是 " + run(O, `ts(${NOW - 600})`) + " 的");
    has(o2, "1 在等"); has(o2, "还有 3 个没跑"); has(o2, "暂停时优雅终止进程"); has(o2, "限定卡 0,1"); has(o2, "2026-11-08 10:00 登记");
    has(grp("srv-old3"), "1 跑完");
    // 项目配置写着 srv-b 的 jobs/b3.txt、哪台都没登记：只显示；srv-gone 的登记读不到：不算没登记，另写一句
    has(sec, "只显示（配置列着、未分配主机）1 条"); has(sec, "jobs/b3.txt"); ok(!sec.includes("jobs/b7.txt"), "读不到登记的车道不该进“只显示”");
    has(sec, "另有 1 条车道所在主机的登记读不到"); has(tips(sec), "srv-gone 车道 1");
    ok(!sec.includes("jobs/z.txt") && !sec.includes("jobs/q1.txt"), "别的项目的登记混进来了");
    ok(!sec.includes("labmon worker add") && !sec.includes("labmon host list"), "主机与队列不应再暴露裸 CLI 占位命令");
    has(sec, "由实验会话按上方可用算力范围提交");
    ok(!/data-reg="(mv|rm)" data-h="[^"]*" data-r=/.test(sec), "逐条的搬、移除该去掉了");
    clean(b, "proj-b 的抽屉");
    // proj-a：主机清单里已没有的 old-id 上的登记
    const pa = drw(O, "#/p/proj-a/manage"); has(pa, "主机清单里没有"); has(pa, "jobs/z.txt"); has(pa, "运行中 2 个"); has(pa, "还有 2 个没跑"); clean(pa, "proj-a 的抽屉");
  });
  t("manage", "主机与队列：对不上车道时在用主机按 worker 状态数（todo 里这条清单还会跑的、running）；没有登记数据、没有登记时各有说明", () => {
    const n = run(O, `regRow(D.regs[0], D.regs[0].queues[0], {id: "proj-a", lanes: []})`);
    has(n, "下一轮采集后显示"); has(n, "运行中 2 个");
    has(run(O, `regRow(D.regs[0], {root: "/data/me/none", jobs: "x.txt", project: "proj-b", empty: true}, {id: "proj-b", lanes: []})`), "空着");
    has(run(O, `regRow(D.regs[0], {root: "/data/me/none", jobs: "s.txt", project: "proj-b", empty: true, sleeping: true}, {id: "proj-b", lanes: []})`), "已休眠");
    ok(run(O, `regTally(D.regs[0], [{root: "/data/me/none", jobs: "x.txt", project: "proj-b", empty: true}], {id: "proj-b", lanes: []}).done`) === 1, "状态里 empty 的登记该算跑完");
    has(run(O, `regRow({host: "x", state: "returned"}, {root: "/r", jobs: "j.txt"}, {id: "p", lanes: []})`), "进度没读到");
    // 暂停、drain 的清单推演里没有（forecast 排除），todo 里照样列着：按 todo 数，不当成空着；todo 里也没有、又没标 empty 的说不出（Codex 审查 #105）
    run(O, `SAVEDT = D.hosts[0].status.todo; D.hosts[0].status.todo = [{project: "proj-b", root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", jobs: ["x1", "x2", "x3"], held: "pause"}]`);
    const Q5 = `{root: "/data/me/proj-b/q2/", jobs: "jobs/b5.txt", project: "proj-b", empty: false}`, NQ = `{root: "/x", jobs: "jobs/none.txt", project: "proj-b", empty: false}`;
    has(run(O, `regRow(D.regs[0], ${Q5}, {id: "proj-b", lanes: []})`), "还有 3 个没跑");
    const ty = run(O, `regTally(D.regs[0], [${Q5}, ${NQ}], {id: "proj-b", lanes: []})`);
    ok(ty.wait === 1 && ty.unk === 1 && !ty.done, "todo 里还有的算在等、说不出的单列：" + JSON.stringify(ty));
    has(run(O, `tallyHtml(${JSON.stringify(ty)}, 2)`), "1 条没读到进度");
    has(run(O, `regRow(D.regs[0], ${NQ}, {id: "proj-b", lanes: []})`), "进度没读到");
    // 对上了车道、但项目探针没读到它（serve 给的 run、unfinished 是空值）：退回 worker 状态，按 todo 数（Codex 审查 #105）
    const LN = `{id: "proj-b", lanes: [{host: D.regs[0].host, root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", label: "车道 9", run: null, unfinished: null}]}`;
    const mv = run(O, `regRow(D.regs[0], ${Q5}, ${LN})`);
    has(mv, "还有 3 个没跑"); has(mv, "车道 9");
    run(O, `SAVEDR = D.hosts[0].status.running; D.hosts[0].status.running = [{project: "proj-b", root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", name: "x1"}]`);
    const mr = run(O, `regRow(D.regs[0], ${Q5}, ${LN})`);
    has(mr, "运行中 1 个"); has(mr, "还有 2 个没跑");
    run(O, "D.hosts[0].status.running = SAVEDR");
    run(O, "D.hosts[0].status.todo = SAVEDT");
    has(run(O, 'projRegSec({id: "nobody", lanes: []})'), "哪台主机上都没有登记这个项目的清单");
    const R = run(O, "JSON.stringify(D.regs)");
    has(run(O, 'delete D.regs; projRegSec(D.projects[0])'), "还没有登记数据"); run(O, `D.regs = ${R}`);
  });
  // 项目配置的一次输入（页面上 input / change 事件经 cfgInput 记进草稿）
  const cfIn = (C, k, v, p = "proj-a", how = "input") => run(C, `cfgInput({dataset: {cf: ${JSON.stringify(k)}, p: ${JSON.stringify(p)}}, value: ${JSON.stringify(v)}}, ${JSON.stringify(how)})`);
  const cfSec = h => h.slice(h.indexOf("<b>项目配置</b>"), h.indexOf("<b>归档这个项目</b>"));
  t("manage", "项目配置（#133）：控件一直显示、从现值起（没有「修改」）；档位与范围取 cfg.spec；只读的三块；计划项的进度、自动归出来的、没归组的；没改时没有保存条", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const sc = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(!sc.includes('data-cfb="edit"'), "不该再有「修改」");
    has(sc, 'data-cf="title" data-p="proj-a" value="Alpha 实验" maxlength="60"');
    has(sc, '<details class="dfold cf-adv" data-cfadv="proj-a">', "采集节奏与告警阈值默认折叠进高级配置");
    has(sc, "采集 2 分钟 · 刷新 ", "高级配置折叠区动态回显采集与刷新摘要");
    has(sc, "收起 24 小时", "高级配置折叠区动态回显收起时长摘要");
    has(sc, 'aria-label="采集间隔常用档"', "采集间隔改用紧凑胶囊档位组");
    has(sc, 'data-cfsel="interval" data-v="120" data-p="proj-a"', "采集间隔包含 120 档胶囊");
    has(sc, 'data-cfsel="hide_done_hours" data-v="24" data-p="proj-a"', "收起已完改用紧凑胶囊档位组");
    ok(!sc.includes("<select"), "项目常用时长档不得使用原生 <select>");
    ok(/class="wq on" role="radio" aria-checked="true" data-cfsel="interval" data-v="120"[^>]*>[^<]*（缺省）<\/button>/.test(sc), "现值那档该选中且缺省那档标出");
    has(sc, 'data-cfsel="interval" data-v="30"'); has(sc, 'data-cfsel="hide_done_hours" data-v="168"'); has(sc, 'data-cfsel="interval" data-v="__custom__" data-p="proj-a">自定义</button>'); has(sc, 'class="rhy"');
    // 点击自定义胶囊立即展开同行数字输入框，范围与步长取 cfg.spec
    run(O, `cfgSelChange({dataset: {cfsel: "interval", v: "__custom__", p: "proj-a"}})`);
    const scCus = cfSec(run(O, 'document.getElementById("drwp").innerHTML'));
    has(scCus, 'data-cf="interval" data-p="proj-a" value="120" min="30" max="3600" step="1"', "切自定义后立即露出数字输入框");
    run(O, `CF_CUSTOM.delete("proj-a:interval")`);
    // 取值范围、缺省取 cfg.spec（config.cfg_spec），页面不另抄一份
    run(O, "D.projects[0].cfg.spec.interval.lo = 45; D.projects[0].cfg.spec.interval.dft = 60");
    run(O, `cfgSelChange({dataset: {cfsel: "interval", v: "__custom__", p: "proj-a"}})`);
    const s2 = cfSec(drw(O, "#/p/proj-a/manage")); has(s2, 'value="120" min="45" max="3600"'); ok(/data-cfsel="interval" data-v="60"[^>]*>[^<]*（缺省）<\/button>/.test(s2), "缺省档没跟着 spec");
    run(O, `CF_CUSTOM.delete("proj-a:interval"); D.projects[0].cfg.spec.interval.lo = 30; D.projects[0].cfg.spec.interval.dft = 120`);
    // #396：移除暴露宿主机路径的 .idg 卡片与 monitor.toml 路径复制框，保留简洁说明（项目 id 已在抽屉副标题展示）
    ok(!sc.includes('class="idg"'), "项目配置顶部不应再渲染暴露宿主机路径的 .idg 卡片");
    ok(!sc.includes("/Users/me/.local/state/labmon/projects/proj-a/monitor.toml"), "项目配置不应暴露宿主机配置路径");
    ok(!sc.includes("/Users/me/.local/state/labmon/projects/proj-a/out"), "项目配置不应暴露宿主机输出目录");
    has(sc, "配置以看板为准，保存后自动同步给实验会话"); ok(!sc.includes("重启看板服务才生效"), "#161 后 id 与输出目录不再靠重启生效");
    // 计划项：写明的能改名、换色、排顺序，带这组的进度；自动归出来的名字与颜色只读、标「自动」，也能排顺序（#150）；没归组的另写
    has(sc, 'data-cf="g:0" data-p="proj-a" value="E1 主实验"'); has(sc, 'type="color" data-cf="gc:0" data-p="proj-a" value="#7F77DD"'); has(sc, "6 个 · 跑完 3 · ");
    has(sc, "失败 1"); has(sc, "在跑 1"); has(sc, "2 个 · 跑完 0"); has(sc, '<span class="gp-l">ext_</span>'); has(sc, ">自动</span>"); has(sc, "另有 2 个任务没归进任何组（名字里没有 _ 或 - 前缀）");
    has(sc, 'data-cfb="up:0" data-p="proj-a" class="cf-x" aria-label="上移" disabled', "第一项不能再上移"); has(sc, 'data-cfb="down:2" data-p="proj-a" class="cf-x" aria-label="下移" disabled');
    has(sc, 'data-cf="auto_groups" data-p="proj-a" checked');
    // 里程碑：日期框 + 可不填的时刻框 + 名字；告警：数字嵌在句子里，日志静默关着时置灰
    has(sc, 'type="date" data-cf="md:0" data-p="proj-a" value="2026-11-07"'); has(sc, 'type="time" data-cf="mt:0" data-p="proj-a" value=""'); has(sc, 'data-cf="mt:1" data-p="proj-a" value="12:00"');
    has(sc, 'data-cf="ml:1" data-p="proj-a" value="投稿截止"'); has(sc, 'data-ax="proj-markers"');
    has(sc, 'data-cf="a:gpu_idle_util" data-p="proj-a" value="5"'); has(sc, "关着：不报"); ok(!/data-cf="logon"[^>]*checked/.test(sc), "log_silent_min 为 0 时开关该关着");
    has(sc, '<div class="cf-save" data-cfv="save"></div>', "没改动时保存条该空着"); ok(!sc.includes("锁定了采集间隔"), "没定死间隔的不该提示");
    // 启动参数定了间隔的：那一行整排置灰、写明；日志静默开着
    const sb = cfSec(drw(O, "#/p/proj-b/manage"));
    has(sb, "看板服务启动时锁定了采集间隔"); has(sb, 'class="fr off" data-f="interval"'); has(sb, 'aria-label="采集间隔常用档"'); has(sb, 'data-cfsel="interval" data-v="120" data-p="proj-b" disabled');
    ok(/data-cf="logon" data-p="proj-b" checked/.test(sb), "日志静默开着"); has(sb, 'data-cf="a:log_silent_min" data-p="proj-b" value="30"'); has(sb, 'data-cf="auto_groups" data-p="proj-b" >');
    has(sb, "还没有计划项");
    ok(/@media \(max-width: 600px\) \{[^}]*\.rg, \.fr \{ grid-template-columns: minmax\(0, 1fr\); \}/.test(ovHtml), "窄屏抽屉的行该上下排");
    // 窄屏按钮占满一行只给行上的按钮，弹窗里的「换过去」「取消」不撑满（不然挤出弹窗）；没有名字的行（里程碑、计划项、告警）只有一列，不挤进名字那列
    has(ovHtml, ".rg-b > .popw > .btn { width: 100%"); has(ovHtml, ".dz-r > .pop-l > .popw > .btn { width: 100%"); ok(!/\n {2}\.(rg-b|dz-r) \.btn \{/.test(ovHtml), "窄屏的按钮规则别管到弹窗里");
    for (const f of ["title", "markers", "groups", "al-gpu", "al-stale", "al-log"]) ok(new RegExp(`class="fr wide" data-f="${f}"`).test(sc), f + " 该占整行");
  });
  t("manage", "项目配置：“数据过期”那行写实际门槛（cfg.stale，与 labmon wait 同一个），填的值小于下限时说明不起作用、不再标“易误报”；草稿改采集间隔或这项时跟着变（#141）", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const al = id => { const h = cfSec(drw(O, `#/p/${id}/manage`)); return text(h.slice(h.indexOf('data-f="al-stale"'), h.indexOf('data-f="al-log"'))); };
    has(al("proj-a"), "实际按 7 分钟：至少等 3 次采集（每 2 分钟）加 1 分钟，填的 5 分钟不起作用", "采集 2 分钟、填 5：" + al("proj-a"));
    ok(!/误报|约 [\d.]+ 次采集/.test(al("proj-a")), "旧说法还在：" + al("proj-a"));
    has(al("proj-b"), "实际按 6 分钟：填的 5 分钟加 1 分钟", "--interval 定死时按 monitor.toml 的间隔（cfg.stale.iv）：");
    run(O, "D.projects[0].cfg.stale.s = 999");                        // 没改草稿时直接用后端算好的
    has(al("proj-a"), "实际按 17 分钟"); run(O, "D.projects[0].cfg.stale.s = 420");
    cfIn(O, "a:stale_min", "10"); has(al("proj-a"), "实际按 11 分钟：填的 10 分钟加 1 分钟");
    run(O, `cfgSelChange({dataset: {cfsel: "interval", p: "proj-a"}, value: "300"})`); has(al("proj-a"), "实际按 16 分钟：至少等 3 次采集（每 5 分钟）加 1 分钟，填的 10 分钟不起作用");
    cfIn(O, "a:stale_min", "1", "proj-b"); has(al("proj-b"), "实际按 4 分钟：至少等 3 次采集（每 1 分钟）");
    run(O, "CFE = Object.create(null)");
  });
  t("manage", "项目配置（#133）：打字只记草稿，改了的行标出、「原 X ↺」单项还原，保存条写改了几项与对照；档位、上下移、换色、加删里程碑；只交改了的项", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    cfIn(O, "title", " 新标题 ");
    let f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/class="fr wide dirty" data-f="title"/.test(f), "改了的行没标出"); has(f, "改了 <b>1</b> 项：标题"); has(f, "保存配置"); has(f, "原 「Alpha 实验」 ↺");
    ok(!cfSec(drw(O, "#/p/proj-b/manage")).includes("改了 <b>"), "草稿按项目各存一份");
    run(O, `cfgAct("undo:title", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, 'data-cf="title" data-p="proj-a" value="Alpha 实验"'); ok(!run(O, '"proj-a" in CFE'), "还原后没改动了，草稿该丢掉");
    run(O, `cfgSelChange({dataset: {cfsel: "interval", p: "proj-a"}, value: "300"})`); cfIn(O, "a:gpu_idle_min", "30"); cfIn(O, "g:1", "消融 B"); cfIn(O, "gc:0", "#112233", "proj-a", "change");
    cfIn(O, "md:0", "2026-11-08"); run(O, `cfgInput({dataset: {cf: "auto_groups", p: "proj-a"}, checked: false}, "change")`);
    run(O, `cfgAct("down:0", "proj-a"); cfgAct("mdel:1", "proj-a"); cfgAct("madd", "proj-a")`); cfIn(O, "md:1", "2026-12-01"); cfIn(O, "mt:1", "18:30"); cfIn(O, "ml:1", "答辩");
    f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(f.indexOf('value="消融 B"') < f.indexOf('value="E1 主实验"'), "下移后顺序没变"); has(f, 'data-cf="ml:1" data-p="proj-a" value="答辩"'); has(f, 'data-cf="mt:1" data-p="proj-a" value="18:30"');
    ok(/class="wq on" role="radio" aria-checked="true" data-cfsel="interval" data-v="300"/.test(f), "选中的那档应选中"); has(f, '<details class="dfold cf-adv" data-cfadv="proj-a" open>', "有高级配置改动时应自动展开"); has(f, "改了 <b>5</b> 项");
    run(O, `cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, '<pre class="cf-diff">'); has(f, "- interval = 120"); ok(!f.includes("/Users/me/.local/state/labmon"), "改动预览不应暴露宿主机路径"); has(f, "+ interval = 300"); has(f, "[[groups]] id = &quot;E1&quot;"); has(f, "+ color = &quot;#112233&quot;"); has(f, "收起改动");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["project/config", {project: "proj-a", set: {interval: "300", auto_groups: false, alerts: {gpu_idle_min: "30"},
      groups: [{id: "abl", label: "消融 B"}, {id: "E1", label: "E1 主实验", color: "#112233"}], markers: [{date: "2026-11-08", label: "开题"}, {date: "2026-12-01 18:30", label: "答辩"}]}}]]), run(O, "JSON.stringify(SF)"));
    has(drw(O, "#/p/proj-a/manage"), "正在保存…", "提交中按钮置灰");      // 回执要等 fetch 的 promise（check.js 同步跑，不等），这里直接放
    run(O, `CFE = Object.create(null); CFMSG = {pid: "proj-a", msg: "改了 proj-a 的 monitor.toml"}`); has(drw(O, "#/p/proj-a/manage"), "改了 proj-a 的 monitor.toml"); ok(!drw(O, "#/p/proj-b/manage").includes("改了 proj-a 的 monitor.toml"), "proj-a 的回执不应串到 proj-b"); run(O, "CFMSG = null");
    // 日志静默的开关：打开取原值或 30
    run(O, `cfgInput({dataset: {cf: "logon", p: "proj-a"}, checked: true}, "change")`); has(cfSec(drw(O, "#/p/proj-a/manage")), 'data-cf="a:log_silent_min" data-p="proj-a" value="30"');
    run(O, `SF = []; cfgAct("save", "proj-a")`); ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({alerts: {log_silent_min: "30"}}), JSON.stringify(run(O, "SF")));
    run(O, "CFE = Object.create(null)");
  });
  t("manage", "计划项拖动排顺序（#146）：只从把手起拖，拖着时其余行让位、占位跟着落点走，松手按占位改草稿顺序；Esc、拖出列表、行被换掉都取消；拖着时定时刷新不重画；列表滚了落点跟着算", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const sc = cfSec(drw(O, "#/p/proj-a/manage"));
    has(sc, '<div class="gp-list"><div class="gp-row" data-f="g:0"', "写明的计划项包在一个列表里"); has(sc, '<span class="gp-hd" data-sort'); ok(!sc.includes("draggable"), "原生 drag 该删掉");
    has(sc, "按住 ⋮⋮ 拖动或 ↑↓ 排顺序");
    has(ovHtml, ".gp-hd[data-sort] { cursor: grab; touch-action: none;", "触屏从把手拖时不滚页面");
    // 列表 3 行：高 30、间距 4（每行占 34），列表顶在 100 - SCR（SCR 是滚过的距离）
    run(O, `D.projects[0].cfg.groups.push({id: "x3", label: "第三组", color: "#123456"}); SCR = 0;
      SL = document.createElement("div"); SL.getBoundingClientRect = () => ({left: 0, right: 400, top: 100 - SCR, bottom: 198 - SCR, width: 400, height: 98});
      SR = [0, 1, 2].map(i => { const r = document.createElement("div"); r.dataset = {gi: String(i), p: "proj-a"}; r.matches = s => s === ".gp-row[data-gi]"; r.closest = s => s === ".gp-row[data-gi]" ? r : null;
        r.getBoundingClientRect = () => ({left: 0, right: 400, top: 100 - SCR + 34 * i, bottom: 130 - SCR + 34 * i, width: 400, height: 30});
        r.hd = {closest: s => s === ".gp-hd[data-sort]" ? r.hd : s === ".gp-row[data-gi]" ? r : null, setPointerCapture() {}, releasePointerCapture() {}};
        return r; });
      SL.append(...SR);
      order = () => cfgEdit(D.projects[0]).v.groups.filter(g => !g.auto).map(g => g.id).join(",");
      ph = () => SL.children.find(x => x.className === "sort-ph");
      tf = () => SR.map(r => r.style.transform || "").join("|");`);
    const P = (type, tgt, x, y) => fire(O, type, tgt, {clientX: x, clientY: y, pointerId: 1, button: 0});
    const row = i => run(O, `SR[${i}]`), hd = i => run(O, `SR[${i}].hd`), S = k => run(O, `SORT && SORT.${k}`);
    ok(run(O, "order()") === "E1,abl,x3", run(O, "order()"));
    P("pointerdown", row(0), 50, 115); ok(run(O, "SORT") === null, "从行上别处按下不该起拖（点名字改名）");
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 51, 117);
    ok(run(O, "SORT && !SORT.on && !ph() && !editing()"), "挪不到 4 像素不算拖");
    P("pointermove", hd(0), 50, 140);
    ok(S("on") && run(O, "editing()"), "拖着时 editing() 该为真"); ok(run(O, 'SR[0].classList.contains("sort-lift") && SR[1].classList.contains("sort-shift")'), "被拖的行该抬起、其余行该能让位");
    ok(S("to") === 0 && run(O, "ph().style.top") === "0px" && run(O, "SR[0].style.transform") === "translateY(25px)", `还没过下一行的中线：${S("to")} ${run(O, "ph().style.top")} ${run(O, "SR[0].style.transform")}`);
    P("pointermove", hd(0), 50, 150);
    ok(S("to") === 1 && run(O, "ph().style.top") === "34px" && run(O, "tf()") === "translateY(35px)|translateY(-34px)|", `过了第二行中线：第二行上移让位、占位挪到第二格：${S("to")} ${run(O, "ph().style.top")} ${run(O, "tf()")}`);
    ok(run(O, "PENDING = false; render(false); PENDING") === true, "拖着时定时刷新该挡下（记 PENDING），不换掉拖着的行");
    P("pointermove", hd(0), 50, 190);
    ok(S("to") === 2 && run(O, "ph().style.top") === "68px" && run(O, "tf()") === "translateY(75px)|translateY(-34px)|translateY(-34px)", `拖到最后：${S("to")} ${run(O, "ph().style.top")} ${run(O, "tf()")}`);
    P("pointermove", hd(0), 50, 115);
    ok(S("to") === 0 && run(O, "ph().style.top") === "0px" && run(O, "tf()") === "translateY(0px)||", `拖回原处，让位的行回去：${run(O, "tf()")}`);
    P("pointermove", hd(0), 50, 150); ok(S("to") === 1);
    run(O, "SCR = 34"); fire(O, "scroll", run(O, "document.body"));          // 指针不动、只滚了列表（滚轮、触控板）：不等下一次 pointermove（Codex 审查 #148）
    ok(S("to") === 2 && run(O, "SR[0].style.transform") === "translateY(69px)", `列表往上滚了一行、指针不动：落点跟着往下一格 ${S("to")} ${run(O, "SR[0].style.transform")}`);
    run(O, "SCR = 0"); fire(O, "scroll", run(O, "document.body")); ok(S("to") === 1, "滚回来落点跟着回来：" + S("to"));
    P("pointermove", hd(0), 50, 190); P("pointerup", hd(0), 50, 190);
    ok(run(O, "order()") === "abl,x3,E1", "松手该落在占位处：" + run(O, "order()"));
    ok(run(O, "SORT === null && !ph() && !editing() && tf() === '||' && !SR[0].classList.contains('sort-lift') && !SR[1].classList.contains('sort-shift')"), "松手后样式与占位该清掉");
    has(cfSec(drw(O, "#/p/proj-a/manage")), "改了 <b>1</b> 项：计划项", "落下只改草稿、进保存条");
    // Esc 取消：回原位，抽屉不跟着关
    P("pointerdown", hd(2), 50, 183); P("pointermove", hd(2), 50, 110); ok(S("to") === 0, "从第三行拖到最上：" + S("to"));
    fire(O, "keydown", run(O, "document.body"), {key: "Escape"});
    ok(run(O, "SORT === null && !ph() && tf() === '||'") && run(O, "order()") === "abl,x3,E1", "Esc 该取消拖动：" + run(O, "order()"));
    ok(run(O, "DKEY") === "proj:proj-a", "Esc 只取消拖动，不连带关抽屉");
    // 拖出列表：被拖的行变淡、占位收起，松手不改
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 50, 190); ok(S("to") === 2);
    P("pointermove", hd(0), 520, 190);
    ok(S("out") && S("to") === 0 && run(O, "ph().hidden") && run(O, "SR[0].classList.contains('sort-out')") && run(O, "tf()").endsWith("||"), "拖出列表：落点回原位、占位收起");
    P("pointerup", hd(0), 520, 190); ok(run(O, "SORT === null") && run(O, "order()") === "abl,x3,E1", "拖出列表松手不该改顺序：" + run(O, "order()"));
    // 拖着时行被别的重画换掉了：取消
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 50, 190); run(O, "SR[0].isConnected = false"); P("pointermove", hd(0), 50, 191);
    ok(run(O, "SORT === null") && run(O, "order()") === "abl,x3,E1", "行没了该取消");
    run(O, "D.projects[0].cfg.groups.pop(); CFE = Object.create(null)");
  });
  t("manage", "自动归出的计划项也能排顺序（#150）：和写明的同一个列表、有把手与 ↑↓；挪到写明的之间的（及排到别的自动组前面的）保存时写成 [[groups]]，末尾照原先后的留给自动归组；「看改动」列出新块", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    let f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/<div class="gp-row auto" data-f="g:2" data-gi="2" data-p="proj-a"><span class="gp-hd" data-sort/.test(f), "自动组该在同一个列表里、带把手");
    has(f, 'data-cfb="up:2" data-p="proj-a" class="cf-x" aria-label="上移"'); ok(!f.includes("保存后写明") && !f.includes('data-cf="g:2"'), "没挪时不写、名字只读");
    run(O, `cfgAct("up:2", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/<div class="gp-row auto new" data-f="g:1"[^]*?ext_[^]*?保存后写明/.test(f), "挪到写明的之间该标「保存后写明」"); has(f, "改了 <b>1</b> 项：计划项");
    run(O, `cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    for (const x of ["+ [[groups]]", "+ id = &quot;ext_&quot;", "+ label = &quot;ext_&quot;", "+ prefix = &quot;ext_&quot;", "+ color = &quot;#BA7517&quot;", "[[groups]] 顺序改成 <span class=\"a\">E1 主实验、ext_、消融</span>"]) has(f, x);
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({groups: [{id: "E1", label: "E1 主实验"}, {id: "ext_", label: "ext_", color: "#BA7517", auto: true}, {id: "abl", label: "消融"}]}), JSON.stringify(run(O, "SF")));
    // 挪回去：没改动，草稿丢掉
    run(O, `Object.assign(CFE["proj-a"], {busy: false, show: false}); cfgAct("down:1", "proj-a")`); cfSec(drw(O, "#/p/proj-a/manage")); ok(!run(O, '"proj-a" in CFE'), "挪回原处该没改动");
    // 两个自动组：后一个排到前一个前面，只写它（接在写明的末尾，不算换顺序）；末尾照原先后的 ext_ 留给自动归组
    run(O, `D.projects[0].groups = [...D.projects[0].groups, {id: "zz_", label: "zz_*", color: "#123123", auto: true, total: 1, done: 0, failed: 0, running: 1, queued: 0}]`);
    run(O, `cfgAct("up:3", "proj-a"); cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/data-f="g:2"[^]*?保存后写明[^]*?data-f="g:3"[^]*?>自动<\/span>/.test(f), "zz_ 该写、ext_ 不写"); has(f, "+ id = &quot;zz_&quot;"); ok(!f.includes("顺序改成") && !f.includes("&quot;ext_&quot;"), "只接在末尾不算换顺序");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set.groups")) === JSON.stringify([{id: "E1", label: "E1 主实验"}, {id: "abl", label: "消融"}, {id: "zz_", label: "zz_", color: "#123123", auto: true}]), JSON.stringify(run(O, "SF")));
    // 改着时新归出来的自动组：不进草稿，只读列在后面
    run(O, `CFE["proj-a"].busy = false; D.projects[0].groups = [...D.projects[0].groups, {id: "new_", label: "new_*", color: "#321321", auto: true, total: 1, done: 0, failed: 0, running: 0, queued: 1}]`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); ok(/<div class="gp-row auto"><span class="gp-hd"><\/span>[^]*?new_\*/.test(f), "改着时新归出来的该只读列在后面");
    // 保存后快照里已是写明的（cfg.groups 有了、项目快照还标 auto）：不重复列
    run(O, `CFE = Object.create(null); D.projects[0].cfg.groups.push({id: "zz_", label: "zz_", color: "#123123"})`);
    ok(run(O, `cfgDraft(D.projects[0].cfg, D.projects[0]).groups.map(g => g.id + (g.auto ? "*" : "")).join(",")`) === "E1,abl,zz_,ext_*,new_*", run(O, `cfgDraft(D.projects[0].cfg, D.projects[0]).groups.map(g => g.id).join(",")`));
    run(O, `CFE = Object.create(null); D.projects[0].cfg.groups.pop(); D.projects[0].groups = D.projects[0].groups.filter(g => !["zz_", "new_"].includes(g.id))`);
  });
  t("manage", "项目配置（#1091）：单组继承项目主色时抽屉色一致，选回同色不脏，改回默认紫 #7f77dd 正确识别并提交", () => {
    const G0 = run(O, "JSON.stringify(D.projects[0].cfg.groups)");
    const PG0 = run(O, "JSON.stringify(D.projects[0].groups)");
    try {
      run(O, `CFE = Object.create(null); CFMSG = null;
        D.projects[0].cfg.groups = [{id: "E1", label: "主实验", color: "#378ADD"}];
        D.projects[0].groups = [{id: "E1", label: "主实验", color: "#378ADD", auto: false, total: 3, done: 1, failed: 0, running: 1, queued: 1}]`);
      const sc = cfSec(drw(O, "#/p/proj-a/manage"));
      has(sc, 'type="color" data-cf="gc:0" data-p="proj-a" value="#378ADD"', "管理抽屉单组取色框应展示继承的项目主色");
      // 选回小写同色不算改动，只改标题也不携带 groups
      cfIn(O, "gc:0", "#378add", "proj-a", "change");
      ok(!run(O, '"proj-a" in CFE'), "大小写同色回选不应产生脏草稿");
      cfIn(O, "title", "只改标题不固化组色");
      run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`);
      ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["project/config", {project: "proj-a", set: {title: "只改标题不固化组色"}}]]), run(O, "JSON.stringify(SF)"));
      // 显式改选默认紫 #7f77dd：cfgDiff 必须检测到变更并在 set.groups 中带 color
      run(O, "CFE = Object.create(null)");
      cfIn(O, "gc:0", "#7f77dd", "proj-a", "change");
      run(O, `cfgAct("diff", "proj-a")`);
      const df = cfSec(drw(O, "#/p/proj-a/manage"));
      has(df, '- color = &quot;#378ADD&quot;'); has(df, '+ color = &quot;#7f77dd&quot;');
      run(O, `SF = []; cfgAct("save", "proj-a")`);
      ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({groups: [{id: "E1", label: "主实验", color: "#7f77dd"}]}), JSON.stringify(run(O, "SF")));
    } finally {
      run(O, `CFE = Object.create(null); D.projects[0].cfg.groups = ${G0}; D.projects[0].groups = ${PG0}`);
    }
  });
  t("manage", "项目配置（#133）：当场校验改了的项（说法与范围同 config），出错的行标红、不能保存；服务端按 field 报的标到那一行；撤销；保存只交改过的项（Codex 审查 #128）", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    cfIn(O, "interval", "5"); let f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, 'class="fr dirty err" data-f="interval"'); has(f, "采集间隔要在 30–3600 秒之间"); ok(/<button class="btn pri" data-cfb="save" data-p="proj-a" disabled/.test(f), "有错时保存该置灰");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`); ok(run(O, "SF.length") === 0, "有错还发了请求");
    cfIn(O, "interval", "90.5"); has(cfSec(drw(O, "#/p/proj-a/manage")), "采集间隔要填整数");
    cfIn(O, "g:0", ""); has(cfSec(drw(O, "#/p/proj-a/manage")), "名字不能空，最多 40 个字");
    run(O, `cfgAct("reset", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage")); ok(!run(O, '"proj-a" in CFE'), "撤销后草稿该丢掉"); ok(/class="wq on" role="radio" aria-checked="true" data-cfsel="interval" data-v="120"/.test(f), "撤销后采集间隔胶囊应恢复 120");
    // 服务端校验不过：带 field 的标到那一行，不带的写在保存条里；草稿留着
    cfIn(O, "refresh", "20"); run(O, `Object.assign(CFE["proj-a"], {err: "页面刷新改不了", field: "refresh"})`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); has(f, 'class="fr dirty err" data-f="refresh"'); has(f, '<span class="cf-err">页面刷新改不了</span>'); has(f, 'data-cf="refresh" data-p="proj-a" value="20"');
    run(O, `Object.assign(CFE["proj-a"], {err: "monitor.toml 写不进去", field: null})`); has(cfSec(drw(O, "#/p/proj-a/manage")), '<div class="rn-err">monitor.toml 写不进去</div>');
    run(O, "CFE = Object.create(null)");
    // Codex 审查 #128：改着的时候快照里的配置被别处改了，保存只交草稿相对第一次输入时改过的项，不把别处的改动改回去
    cfIn(O, "title", "只改标题"); run(O, "D.projects[0].cfg = {...D.projects[0].cfg, interval: 60, groups: [...D.projects[0].cfg.groups].reverse()}");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["project/config", {project: "proj-a", set: {title: "只改标题"}}]]), run(O, "JSON.stringify(SF)"));
    run(O, "CFE = Object.create(null); D.projects[0].cfg = {...D.projects[0].cfg, interval: 120, groups: [...D.projects[0].cfg.groups].reverse()}");
    // Codex 审查 #136：文件里不带年份的里程碑（load 经 parse_time 认得）按 cfg 带的 ts 填日期框，改别的里程碑不被它挡住，提交时补上年份
    const M0 = run(O, "JSON.stringify(D.projects[0].cfg.markers)");
    run(O, `D.projects[0].cfg.markers[0] = {date: "11-07", label: "开题", ts: new Date(2026, 10, 7, 23, 59, 59).getTime() / 1000}`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); has(f, 'type="date" data-cf="md:0" data-p="proj-a" value="2026-11-07"'); has(f, 'data-cf="mt:0" data-p="proj-a" value=""'); has(f, ">11-07</em>");
    cfIn(O, "ml:1", "截稿"); f = cfSec(drw(O, "#/p/proj-a/manage")); ok(!f.includes("要选日期"), "不带年份的里程碑被当成没选日期");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({markers: [{date: "2026-11-07", label: "开题"}, {date: "2026-11-13 12:00", label: "截稿"}]}), JSON.stringify(run(O, "SF")));
    run(O, `CFE = Object.create(null); D.projects[0].cfg.markers = ${M0}`);
    // Codex 审查 #136：项目 id 叫 constructor、toString、__proto__ 的，草稿不读到原型上的东西，抽屉照样画、照样能改
    for (const id of ["constructor", "toString", "__proto__"]) {
      const h = run(O, `D.projects.push({...D.projects[1], id: ${JSON.stringify(id)}}); projCfgSec(D.projects.at(-1))`); has(h, `data-cf="title" data-p="${id}"`); has(h, '<div class="cf-save" data-cfv="save"></div>');
      cfIn(O, "title", "改一下", id); has(run(O, "projCfgSec(D.projects.at(-1))"), "改了 <b>1</b> 项：标题", id);
      run(O, `cfgAct("reset", ${JSON.stringify(id)}); D.projects.pop()`); ok(!Object.keys(run(O, "CFE")).length, id + " 的草稿没丢掉");
    }
    // file:// 打开的离线页：同一版面、控件全置灰，点了也不记草稿
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = cfSec(run(F, 'document.getElementById("drwp").innerHTML'));
    const ins = [...fh.matchAll(/<input [^>]*data-cf="[^"]*"[^>]*>/g)].map(m => m[0]); ok(ins.length > 10 && ins.every(x => / disabled>$/.test(x)), "离线页的控件该全置灰：" + ins.find(x => !/ disabled>$/.test(x)));
    has(fh, "只读：离线页面不能保存修改，请在看板服务中调整"); ok(!fh.includes("保存配置"));
    run(F, `cfgSelChange({dataset: {cfsel: "interval", p: "proj-a"}, value: "300"}); cfgInput({dataset: {cf: "title", p: "proj-a"}, value: "x"}, "input")`); ok(!Object.keys(run(F, "CFE")).length, "离线页记了草稿");
  });
  t("manage", "调度（可改，与调度卡同一套按钮与同一个「已用 / 应得」条 shareBar）；没有配置、调度数据时各有说明", () => {
    const a = drw(O, "#/p/proj-a/manage"), sa = a.slice(a.indexOf("<b>调度</b>"), a.indexOf("<b>项目配置</b>"));
    has(sa, "×1"); has(sa, "优先中（到 " + run(O, `tsNear(${NOW + 6 * H})`)); has(tips(sa), "所有主机（含之后加入的）"); ok(!sa.includes("总览的调度卡</a>"), "不该再让去总览改");
    has(sa, '<div class="flags"><span class="flag wcap">', "权重胶囊与「优先」「暂停」并列（#143）");
    has(sa, 'data-sch="wd" data-p="proj-a"', "权重 −"); has(sa, 'data-sch="wu" data-p="proj-a"', "权重 +"); ok(!sa.includes('data-sch="w"'), "权重不该再是弹窗按钮"); has(sa, 'data-sch="uf" data-p="proj-a"', "项目级优先：撤销优先"); has(sa, 'data-sch="p" data-p="proj-a"', "暂停按钮");
    ok(!sa.includes('data-p="proj-b"'), "只该有这一个项目的按钮");
    const bar = run(O, "shareBar(D.sched.projects[0])"); has(bar, 'class="due"'); has(sa, bar, "抽屉的份额条"); has(sa, "已用 / 应得（竖线）· 此刻占 1 张卡 · 排队 2 个");
    has(page(O, "#/"), bar, "调度卡的份额条该是同一个"); page(O, "#/p/proj-a/manage");
    // 点权重 +（#280）：不出弹窗、不锁按钮，立即乐观更新胶囊与份额条，350ms 防抖后发 POST /sched/weight；回执写在调度节
    run(O, `POP = null; SF = []; WTM = []; const _st2 = setTimeout; setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { WTM.push(f); return WTM.length; } return _st2(f, ms); };
      fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; schedAct("wu", "proj-a")`);
    ok(run(O, "POP") === null, "点权重不该再开弹窗");
    const pend = drw(O, "#/p/proj-a/manage");
    has(pend, "×1.5", "乐观更新立刻显示新值");
    ok(!/data-sch="wu" data-p="proj-a" aria-label="权重调高" disabled/.test(pend), "调整期间 + 不应锁死");
    has(pend, "/ 43%", "应得份额应随乐观权重立即联动（1.5 ÷ 3.5 ≈ 43%）");
    run(O, "WTM.pop()()");
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-a", weight: 1.5}]]), run(O, "JSON.stringify(SF)"));
    run(O, `SWB.clear(); WED = null; SMSG = "改好了"`); has(drw(O, "#/p/proj-a/manage"), "改好了"); run(O, "SMSG = null");
    const b = drw(O, "#/p/proj-b/manage"); has(b, "暂停中</span>（只在 "); has(tips(b), "主机页的「临时指令」撤销", "单独下的暂停悬停引导到主机页临时指令撤销"); ok(!tips(b).includes("labmon resume"), "悬停不应再暴露裸 CLI 命令");
    has(b, "×2");
    has(drw(O, "#/p/没有的项目/manage"), "看板服务里没有这个项目");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = run(F, 'document.getElementById("drwp").innerHTML');
    ok(!fh.includes("data-sch"), "file:// 打开的离线页不该有调度按钮"); ok(/>权重<\/span><b class="num">×1<\/b><\/span>/.test(fh), "离线页的权重胶囊只读、没有 −、+");
    const P = run(O, "JSON.stringify(D.projects[0].cfg)");
    has(run(O, "delete D.projects[0].cfg; projCfgSec(D.projects[0])"), "还没有配置摘要"); run(O, `D.projects[0].cfg = ${P}`);
    const S = run(O, "JSON.stringify(D.sched)");
    has(run(O, "D.sched = null; projSchedSec(D.projects[0])"), "还没有调度数据"); run(O, `D.sched = ${S}`);
  });
  t("manage", "恶意快照：抽屉里的登记、车道、配置都转义", () => {
    const E = ovCtx(OVE, RRE), h = drw(E, "#/p/evil/manage");
    clean(h, "evil 的抽屉"); has(h, "/r/" + BADESC); has(h, "加" + BADESC); has(h, "暂停时写停止文件 " + BADESC); has(h, "组" + BADESC); has(h, "g" + BADESC); has(h, "自" + BADESC); has(h, "题" + BADESC);
    ok(!raw(tips(h)), "悬停提示没转义");
  });
  /* ---------- 按主机搬、移除登记（#95，#121 改成按主机）与接上原来的项目 ---------- */
  t("reg", "抽屉每台主机一行（#133）：「换到其他主机」（只有一台能去时写它的名字）、「不用这台」；这项目在这台有任务在跑时置灰；悬停不写“登记”“整台”；主机页「队列」只读；file:// 打开的没有按钮", () => {
    const b = drw(O, "#/p/proj-b/manage"), sec = b.slice(b.indexOf("主机与队列"), b.indexOf("<b>调度</b>"));
    has(b, 'data-reg="mv" data-h="srv-old2" data-p="proj-b"'); has(b, 'data-reg="rm" data-h="srv-old3" data-p="proj-b"'); has(b, "换到其他主机"); has(b, ">换到 借 OWNER</button>"); has(b, ">不用这台</button>");
    ok(!/整台搬|从这台移除/.test(b), "旧按钮名还在"); ok(!/登记|整台/.test(tips(sec.replace(/<details[\s\S]*?<\/details>/g, ""))), "按钮与主机行的悬停不该写内部词：" + tips(sec));
    ok(/data-reg="rm" data-h="srv-a" data-p="proj-b" disabled/.test(b), "srv-a 上 proj-b 有任务在跑：「不用这台」该置灰"); has(tips(b), "有 1 个任务在跑：先暂停或等跑完");
    has(sec, 'class="rg-lg"'); has(sec, 'class="bar thin rg-bar"');
    ok(!/data-reg="rm" data-h="srv-old3" data-p="proj-b" disabled/.test(b), "没在跑的不该置灰");
    page(O, "#/host/srv-a"); run(O, `ST.get = (k, d) => k === "cardOpen" ? {"rec:host": 1} : k === "recTab" ? {host: "queues"} : d; render(true)`);
    const q = el(O, "view").innerHTML, qs = q.slice(q.indexOf("jobs/q1.txt"));
    has(qs, "运行中 2 个"); ok(!qs.includes(`data-reg="mv"`) && !qs.includes(`data-reg="rm"`), "主机页「队列」该只读"); has(qs, "在项目页的「管理」里");
    run(O, `ST.get = (k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d`);
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); ok(!run(F, 'document.getElementById("drwp").innerHTML').includes("data-reg"), "file:// 打开的离线页不该有搬、移除");
  });
  t("reg", "共享盘主机失联时，旧车道在跑记录不阻断「不用这台」，实时运行状态仍阻断", () => {
    const b = run(O, `(() => {
      const x = D.regs.find(r => r.host === "srv-a");
      const h = D.hosts.find(r => r.id === x.host);
      const q = x.queues.find(q => q.project === "proj-b");
      const p = {id: "proj-b", lanes: [{host: x.host, root: q.root, queue: q.jobs, run: 1, stale: true}]};
      const st = h.status;
      try {
        h.status = null;
        const stale = regHostBtns({...x, stale: true}, [q], p);
        h.status = {running: [{root: q.root, queue: q.jobs}]};
        return [stale, regHostBtns({...x, stale: true}, [q], p)];
      } finally { h.status = st; }
    })()`);
    ok(!/data-reg="rm"[^>]* disabled/.test(b[0]), "旧车道在跑记录不该置灰");
    ok(/data-reg="rm"[^>]* disabled/.test(b[1]), "实时在跑时应保持置灰");
  });
  t("reg", "换到别的主机：能去的是同一 worker 目录的别的在用主机，借来的只给别的项目用的置灰；几台能去时弹窗里单选（写空几张卡、租期）；卡号不带、在跑的跑完再走；提交这台这项目的全部清单", () => {
    const to = run(O, `regTo(D.regs[0], "proj-a")`);           // srv-a 上的 proj-a：srv-b 借来只给 proj-b
    ok(to.length === 1 && to[0].id === "srv-b" && to[0].no, JSON.stringify(to));
    const tb = run(O, `regTo(D.regs.find(x => x.host === "srv-old2"), "proj-b")`);
    ok(tb.map(t => t.id).join() === "srv-a,srv-b" && !tb.some(t => t.no), "已归还主机上 proj-b 的登记该能搬到 srv-a、srv-b：" + JSON.stringify(tb));
    ok(run(O, `regTo({...D.regs[0], home: "/别的盘"}, "proj-a").length`) === 0, "worker 目录不同的不该列");
    run(O, `POP = null; regAct("mv", {h: "srv-old2", p: "proj-b"})`);
    const p = drw(O, "#/p/proj-b/manage"), pop = p.slice(p.indexOf('role="dialog"'));
    const popBody = pop.slice(0, pop.indexOf("pop-b"));
    has(pop, 'type="radio" name="regto" data-regto="srv-a" checked'); has(pop, 'data-regto="srv-b"'); has(pop, "张卡"); ok(!popBody.includes("<select"), "该是单选，不是下拉");
    has(pop, "1 条原来限定了 srv-old2（借 X） 的卡号，换过去不限"); has(pop, "把 <b>Beta 实验</b> 在 <b>srv-old2（借 X）</b> 上的 1 条清单改到哪台跑："); has(pop, "实验会话会收到一条消息"); has(pop, "换过去");
    const pin = pop.slice(0, pop.indexOf("pop-b")); ok(!/登记|整台/.test(text(pin)), "确认弹窗不该写内部词：" + text(pin));
    ok(run(O, "POP.to") === "srv-a", "缺省该选第一台能去的：" + run(O, "POP.to"));
    fire(O, "change", {dataset: {regto: "srv-b"}, classList: {contains: () => false}}); ok(run(O, "POP.to") === "srv-b", "点单选没换目标");
    has(drw(O, "#/p/proj-b/manage"), "没跑的到 <b>借 OWNER</b> 接着跑");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }`);
    run(O, `POP = null; regAct("mv", {h: "srv-a", p: "proj-b"}); POP.to = "srv-b"; regAct("mvgo", {h: "srv-a", p: "proj-b"})`);
    const sent = run(O, "SF[0]");
    ok(sent[0] === "reg/move" && sent[1].to === "srv-b" && sent[1].items.map(i => i.jobs).join() === "jobs/b.txt,jobs/bd.txt" && sent[1].items.every(i => i.host === "srv-a" && i.project === "proj-b"),
      "整台搬该带这台这项目的全部登记（收起的也搬）：" + JSON.stringify(sent));
    run(O, `POP = null; SF = []; regAct("rm", {h: "srv-old3", p: "proj-b"})`);
    const rp = drw(O, "#/p/proj-b/manage"); has(rp, "经在用主机代办"); has(rp, "不再跑 <b>Beta 实验</b> 的 1 条清单"); ok(!/登记|整台/.test(text(rp.slice(rp.indexOf(`role="dialog"`), rp.indexOf("pop-b")))), "确认弹窗不该写内部词");
    run(O, `regAct("rmgo", {h: "srv-old3", p: "proj-b"})`);
    ok(JSON.stringify(run(O, "SF[0]")) === JSON.stringify(["reg/rm", {host: "srv-old3", home: "/data/me/labmon", project: "proj-b", items: [{root: "/data/me/proj-b/q8", jobs: "jobs/b8.txt"}]}]),
      "移除该成批发这台这项目的登记：" + JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
  });
  t("reg", "#699 同盘域：两个项目各在一块盘上有域登记（登记视图里两项都叫 domain），各自的「撤回共享清单」都按自己项目那一项发，不取第一项", () => {
    const S = ovCtx(J("overview_shared.json"), RR);
    for (const [pid, home, jobs] of [["proj-a", "/data/me/labmon", "jobs/d.txt"], ["proj-b", "/data/other/labmon", "jobs/e.txt"]]) {
      const b = drw(S, `#/p/${pid}/manage`);
      has(b, `data-reg="rm" data-h="domain" data-p="${pid}"`); has(b, ">撤回共享清单</button>");
      run(S, `POP = null; SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }`);
      run(S, `regAct("rm", {h: "domain", p: "${pid}"})`);
      ok(run(S, "POP && POP.id") === `domain\n${pid}`, `${pid}：点「撤回共享清单」该打开确认：` + JSON.stringify(run(S, "POP")));
      has(drw(S, `#/p/${pid}/manage`), "条同盘共享清单撤回");
      run(S, `regAct("rmgo", {h: "domain", p: "${pid}"})`);
      const sent = run(S, "SF[0]");
      ok(sent && sent[0] === "reg/rm" && sent[1].host === "domain" && sent[1].project === pid && sent[1].home === home && sent[1].items.map(i => i.jobs).join() === jobs,
        `${pid}：撤回该发自己项目那一项的清单：` + JSON.stringify(sent));
      run(S, "POP = null");
    }
    ok(run(S, `regTo(regOf("domain", "proj-b"), "proj-b").length`) === 0, "proj-b 的域在另一块盘上，那块盘上没有在用主机：没有能换去的");
    ok(run(S, `regOf("domain", "proj-b").home`) === "/data/other/labmon" && run(S, `regOf("srv-a", "proj-b").host`) === "srv-a", "regOf 域按项目取、别的按主机取");
  });
  t("reg", "接上原来的项目：这台没有登记时出现，上一台排第一、别的折叠，按项目分组，有没跑完的默认勾上，借来的只能勾给它用的项目", () => {
    const SV = run(O, "JSON.stringify([0, 1].map(i => [D.regs[i].queues, D.hosts[i].status.queues]))");
    ok(!run(O, 'hostPage("srv-a")').includes("接上原来的项目"), "有登记时不该出");
    run(O, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    const h = run(O, 'hostPage("srv-a")'), card = h.slice(h.indexOf("接上原来的项目"), h.indexOf("搬到这台") + 40);
    has(card, "上一台自用主机 <b>srv-old3</b>"); ok(card.indexOf("srv-old3") < card.indexOf("别的已归还主机上还有 2 条"), "上一台该排第一、别的折叠");
    has(card, "jobs/b9.txt"); has(card, "jobs/z.txt"); has(card, "Beta 实验");
    const sel = run(O, "ADOPT.sel"), id = (hh, r, j) => `${hh}\n${r}\n${j}`;
    ok(sel[id("srv-old2", "/data/me/proj-b/q9", "jobs/b9.txt")] === true, "还有没跑完的该默认勾上：" + JSON.stringify(sel));
    ok(sel[id("srv-old3", "/data/me/proj-b/q8", "jobs/b8.txt")] === false, "空着的不该勾");
    ok(sel[id("old-id", "/data/me/proj-a/z", "jobs/z.txt")] === false, "进度说不出的不该勾");
    has(card, "搬到这台（1 条）"); clean(card, "接上卡");
    has(run(O, 'adoptHint("srv-a")'), "上一台 srv-old3 上登记着 1 条队列"); ok(run(O, 'adoptHint("srv-b")') === "", "有登记的不该提示");
    // 借来的主机（只给 proj-b）：proj-a 的那条置灰、不算进去
    run(O, "D.regs[1].queues = []; D.hosts[1].status.queues = []; ADOPT = null");
    const hb = run(O, 'hostPage("srv-b")'); has(hb, "已归还的主机 <b>srv-old2（借 X）</b>"); has(tips(hb), "只给 proj-b 用"); ok(/data-adopt="old-id[^"]*"[^>]*disabled/.test(hb), "别的项目该置灰");
    run(O, `${SV}.forEach(([q, s], i) => { D.regs[i].queues = q; D.hosts[i].status.queues = s; }); ADOPT = null`);
    const F = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", protocol: "file:"});
    run(F, "D.regs[0].queues = []; D.hosts[0].status.queues = []"); ok(!run(F, 'hostPage("srv-a")').includes("接上原来的项目"), "file:// 打开的不该有接上卡");
  });
  t("reg", "恶意快照：换到、不用这台的弹窗与接上卡都转义", () => {
    const E = ovCtx(OVE, RRE);
    run(E, `regAct("mv", {h: "srv-a", p: "evil"})`);
    const a = run(E, `projRegSec(D.projects.find(p => p.id === "evil"))`); clean(a, "换到的弹窗"); ok(!raw(tips(a)), "悬停没转义"); has(a, 'class="pop');
    run(E, `POP = null; regAct("rm", {h: D.regs.find(y => y.host.startsWith("坏")).host, p: D.regs.find(y => y.host.startsWith("坏")).queues[0].project})`);
    const x = run(E, `(() => { const r = D.regs.find(y => y.host.startsWith("坏")); return regHostBtns(r, r.queues, {id: r.queues[0].project, lanes: []}); })()`); clean(x, "不用这台的弹窗"); has(x, "不再跑 <b>");
    run(E, "POP = null; D.regs[0].queues = []; D.hosts[0].status.queues = []; D.regs.at(-1).home = D.regs[0].home; ADOPT = null");
    const c = run(E, 'hostPage("srv-a")'); clean(c, "接上卡"); has(c, "坏" + BADESC);
  });
  t("reg", "项目可用算力（#357）：抽屉「主机与队列」上半区展示不限/指定范围、静态机与共有池勾选、借用机只读区、失效项清理、联动 regTo/adoptCard，且旧给项目用入口已删除", () => {
    const S = ovCtx(OV, RR);
    // 1. 旧「给项目用」卡片与函数已彻底删除
    run(S, "D.regs[0].queues = []; D.hosts[0].status.queues = []");
    ok(!run(S, 'hostPage("srv-a")').includes("给项目用"), "旧给项目用卡片应已删除");
    ok(run(S, 'typeof assignCard === "undefined" && typeof assignDrawer === "undefined" && typeof assignSrc === "undefined" && typeof assignAct === "undefined"'), "旧 assign* 函数应全部删除");
    // 2. proj-a 默认「不限」
    const da = drw(S, "#/p/proj-a/manage");
    has(da, "可用算力"); has(da, "不限"); has(da, "已登记清单"); ok(!da.includes("labmon host list --project proj-a"), "抽屉不应暴露 labmon host list 命令"); clean(da, "proj-a 可用算力不限");
    // 3. proj-b「指定范围」：勾选静态机与逻辑池 pool:shared，下方只读展示自动关联的借用机 srv-b 及组内详情链接
    const db = drw(S, "#/p/proj-b/manage");
    has(db, "指定 2 项"); has(db, 'data-csel="srv-a"'); has(db, 'data-csel="pool:shared"');
    has(db, "自动关联的借用主机（只读）"); has(db, "自动关联"); has(db, "#/hosts/scm/srv/srv-b"); clean(db, "proj-b 可用算力指定范围");
    // 4. 失效项温和提示与清理按钮
    const S2 = ovCtx(OV, RR);
    run(S2, 'D.projects[1].compute = {restricted: true, configured: ["srv-a", "srv-dead", "pool:gone"], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: ["srv-b"], hosts: ["srv-a", "srv-b"], stale: ["srv-dead", "pool:gone"]}');
    const dStale = drw(S2, "#/p/proj-b/manage");
    has(dStale, "已自动忽略失效项"); has(dStale, "srv-dead"); has(dStale, "pool:gone"); has(dStale, 'data-cs="clear-stale"');
    // 5. regTo 与 adoptCard 联动：主机不在项目 compute 范围内时置灰提示
    run(S2, 'D.projects[1].compute = {restricted: true, configured: [], static_hosts: [], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: [], stale: []}');
    const rto = run(S2, 'regTo(D.regs[1], "proj-b")');
    ok(rto.some(t => t.id === "srv-a" && t.no && t.note.includes("可用算力")), "不在项目可用算力范围的目标机应在 regTo 置灰：" + JSON.stringify(rto));
    run(S2, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    const had = run(S2, 'hostPage("srv-a")');
    has(tips(had), "可用算力范围内");
    // 6. 离线 file:// 只读态不显示模式切换与保存按钮
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    const df = drw(F, "#/p/proj-b/manage");
    has(df, "可用算力"); ok(!df.includes('data-cs="save"'), "file:// 不应有保存按钮");
    // 7. 恶意快照转义（含恶意 stale 项）
    const E = ovCtx(OVE, RRE);
    run(E, `D.projects[0].compute = {restricted: true, configured: ["srv-a", ${JSON.stringify(BAD)}], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: [${JSON.stringify(BAD)}]}`);
    clean(drw(E, "#/p/evil/manage"), "恶意快照项目可用算力抽屉");
  });
  ta("reg", "项目可用算力（#357）：切换模式、勾选主机/池、一键清理失效项并提交 POST project/compute", async () => {
    const S = ovCtx(OV, RR, "#/p/proj-a/manage"), sent = [];
    S.fetch = async (u, o) => {
      const b = JSON.parse(o.body); sent.push([u, b]);
      if (b.compute && b.compute.includes("bad")) return {ok: false, status: 409, json: async () => ({error: "主机不在清单中"})};
      return {ok: true, status: 200, json: async () => ({msg: "已更新 proj-a 的可用算力范围", compute: {restricted: b.compute !== null, configured: b.compute, static_hosts: b.compute || ["srv-a"], pools: (b.compute || []).includes("pool:shared") ? ["shared"] : [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: []}})};
    };
    run(S, "collectNow = () => {};");
    // 从不限切到指定范围，勾选 srv-a 与 pool:shared 并保存
    drw(S, "#/p/proj-a/manage");
    run(S, 'csAct("mode:pick", "proj-a")');
    run(S, 'csInput({dataset: {p: "proj-a", csel: "srv-a"}, checked: true}); csInput({dataset: {p: "proj-a", csel: "pool:shared"}, checked: true})');
    has(drw(S, "#/p/proj-a/manage"), "保存可用算力");
    await run(S, 'csAct("save", "proj-a")');
    ok(sent.length === 1 && sent[0][0] === "project/compute" && sent[0][1].project === "proj-a" && JSON.stringify(sent[0][1].compute) === JSON.stringify(["srv-a", "pool:shared"]), "提交负载不对：" + JSON.stringify(sent));
    has(drw(S, "#/p/proj-a/manage"), "已更新 proj-a 的可用算力范围");
    // 清理失效项并保存
    run(S, 'D.projects[0].compute = {restricted: true, configured: ["srv-a", "bad"], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: ["bad"]}; delete CSE["proj-a"]');
    // 直接保存失败时保留草稿并显示错误
    run(S, 'csEdit(D.projects[0]).sel.add("pool:shared")');
    await run(S, 'csAct("save", "proj-a")');
    has(drw(S, "#/p/proj-a/manage"), "主机不在清单中");
    // 点一键清理失效项后再保存成功
    run(S, 'csAct("clear-stale", "proj-a")');
    await run(S, 'csAct("save", "proj-a")');
    ok(JSON.stringify(sent.at(-1)[1].compute) === JSON.stringify(["srv-a", "pool:shared"]), "清理失效项后不应带 bad：" + JSON.stringify(sent.at(-1)));
  });
  t("manage", "缺省快照（没有 regs、项目没有 cfg）：抽屉照样画、写明还没有数据", () => {
    const S = ovCtx(OVS, RR), h = drw(S, "#/p/proj-a/manage");
    clean(h, "缺省快照的抽屉"); has(h, "还没有登记数据"); has(h, "还没有配置摘要"); has(h, "还没有调度数据");
  });
  /* ---------- 归档与恢复（#97） ---------- */
  t("archive", "管理抽屉最下面的危险区（#133）：红框、一句话、「归档项目」；能归档的给确认弹窗（这一轮读到几条登记、删什么留什么），不能的置灰写 archive_block 的原因；离线页、没数据时各有说明", () => {
    const a = drw(O, "#/p/proj-a/manage"), sa = a.slice(a.indexOf("<b>归档这个项目</b>"));
    ok(a.indexOf("<b>项目配置</b>") < a.indexOf("<b>归档这个项目</b>"), "「归档」该在最后"); has(a, '<section class="card dz">'); has(sa, 'class="btn danger" data-pj="a"'); has(sa, "归档项目");
    has(sa, "现在不能归档：还有实验：2 个任务在跑，2 个在等，清单里还有 4 个没跑完"); ok(/data-pj="a" data-p="proj-a" disabled/.test(sa), "有实验时按钮该置灰");
    has(sa, "数据与配置都留着，能恢复"); clean(a, "proj-a 的归档节");
    const b = drw(O, "#/p/proj-b/manage"), sb = b.slice(b.indexOf("<b>归档这个项目</b>"));
    ok(/data-pj="a" data-p="proj-b" >/.test(sb), "能归档时按钮不该置灰：" + sb.slice(0, 600)); ok(!sb.includes("现在不能归档"));
    run(O, 'pjAct("a", "proj-b")');
    const bp = drw(O, "#/p/proj-b/manage");
    has(bp, "<b>归档 Beta 实验</b>"); has(bp, 'data-pj="ago" data-p="proj-b"'); has(bp, "这一轮读到 4 台主机上有它的 6 条登记"); has(bp, "不删：看板上的配置与输出目录");
    run(O, "POP = null");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = run(F, 'document.getElementById("drwp").innerHTML');
    ok(!fh.includes("data-pj"), "file:// 打开的离线页不该有归档按钮"); has(fh, "在本机的看板服务上归档");
    has(drw(ovCtx(OVS, RR), "#/p/proj-a/manage"), "还不知道能不能归档");
  });
  t("archive", "侧栏「已归档 N 个」与已归档的抽屉：路由、列出（移除的登记折起、没动的）、恢复弹窗、关掉回到总览；归档了的项目的管理抽屉指过去", () => {
    page(O, "#/");
    const sd = el(O, "side").innerHTML; has(sd, "已归档 2 个"); has(sd, 'href="#/archived"'); has(tips(sd) + run(O, 'JSON.stringify(navModel(route()).secs.find(g => g.id === "proj").items.find(x => x.href === "#/archived"))'), "Gamma 旧实验、proj-older"); has(run(O, 'JSON.stringify(navModel(route()).secs.find(g => g.id === "proj").items.at(-1))'), "#/project/new");
    const r = run(O, 'route("#/archived")'); ok(r.kind === "home" && r.drw.k === "arch", JSON.stringify(r));
    const h = drw(O, "#/archived");
    has(h, "已归档的项目"); has(h, 'class="card arch-list"'); has(h, '>Gamma 旧实验</b>'); has(h, '>proj-older</b>'); has(h, run(O, `ts(${NOW - 3 * 86400})`));
    has(h, "2 条登记"); has(h, "⚠ 1 项未动"); has(h, "<code>/data/me/gamma/q/<b>jobs/g.txt</b></code>"); has(h, "srv-x（登记没读到）");
    has(h, "无登记"); has(h, "共 2 个");
    ok(!h.includes("<select"), "已归档抽屉排序应使用分段切粒而非 <select>");
    ok(h.indexOf("Gamma") < h.indexOf("proj-older"), "按快照的顺序（新的在前）"); clean(h, "已归档的抽屉");
    run(O, 'pjAct("r", "proj-old")');
    const hp = drw(O, "#/archived"); has(hp, "<b>恢复 Gamma 旧实验</b>"); has(hp, 'data-pj="rgo" data-p="proj-old"'); has(hp, "恢复后需由实验会话重新提交"); ok(!hp.includes("labmon worker add"), "恢复弹窗不应再写裸 CLI");
    run(O, "POP = null; PJMSG = '恢复 proj-old：看板接着采集它'"); has(drw(O, "#/archived"), '<div class="rn-state">恢复 proj-old：看板接着采集它</div>'); run(O, "PJMSG = null");
    run(O, "SAVED = history.replaceState; history.replaceState = (s, t, h) => { location.hash = h; }; closeDrw(); history.replaceState = SAVED");
    ok(O.location.hash === "#/", "关掉没回到总览：" + O.location.hash);
    has(drw(O, "#/p/proj-old/manage"), "已经归档了");
    page(O, "#/");
    const S = ovCtx(OVS, RR); page(S, "#/"); ok(!el(S, "side").innerHTML.includes("已归档"), "没有归档的项目时不该有这一行");
    const sh = drw(S, "#/archived"); has(sh, "没有归档的项目"); ok(!sh.includes('id="arch-q"'), "无归档项目时不渲染搜索排序栏");
  });
  t("archive", "已归档抽屉紧凑列表（#1194）：搜索（标题与 id）、3 种排序、登记展开、清空筛选、关闭复位与防裁切 CSS 守卫", () => {
    const ov = structuredClone(OV);
    ov.archived = [
      {id: "proj-mid", title: "Beta 中等用量", t: NOW - 5 * 86400, revision: "r1", totals: {gpu_h: 25.0, cpu_h: 10.0, jobs: 4},
        regs: [{host: "srv-a", root: "/data/beta", jobs: "jobs/b.txt"}], skipped: []},
      {id: "proj-new", title: "Zeta 最近归档", t: NOW - 1 * 86400, revision: "r2", totals: {gpu_h: 0, cpu_h: 120.0, jobs: 2},
        regs: [], skipped: ["srv-z（离线未摘）"]},
      {id: "proj-heavy", title: "Alpha 重度训练", t: NOW - 10 * 86400, revision: "r3", totals: {gpu_h: 180.5, cpu_h: 40.0, jobs: 12, by_gpu: [{gpu: "A100", gpu_h: 180.5}]},
        regs: [{host: "srv-b", root: "/data/alpha", jobs: "jobs/a.txt"}], skipped: []},
    ];
    const C = ovCtx(ov, RR);
    const h0 = drw(C, "#/archived");
    clean(h0, "已归档抽屉多项目紧凑列表");
    has(h0, "共 3 个");
    ok(h0.indexOf("Zeta 最近归档") < h0.indexOf("Beta 中等用量") && h0.indexOf("Beta 中等用量") < h0.indexOf("Alpha 重度训练"), "默认按最近归档降序");
    ok(h0.includes('<div class="arch-det" hidden>'), "登记明细默认折叠");
    // 展开与收起登记明细
    run(C, 'archAct("exp", {p: "proj-mid"})');
    const hExp = run(C, 'document.getElementById("drwp").innerHTML');
    has(hExp, 'aria-expanded="true"'); has(hExp, '<div class="arch-det"><div class="arch-det-sec">');
    run(C, 'archAct("exp", {p: "proj-mid"})');
    ok(run(C, 'document.getElementById("drwp").innerHTML').includes('aria-expanded="false"'), "再次点击应收起登记明细");
    // 排序：累计用量（GPU 卡·时优先，再 CPU 核·时）
    run(C, 'archAct("sort", {v: "use"})');
    const hUse = run(C, 'document.getElementById("drwp").innerHTML');
    ok(hUse.indexOf("Alpha 重度训练") < hUse.indexOf("Beta 中等用量") && hUse.indexOf("Beta 中等用量") < hUse.indexOf("Zeta 最近归档"), "按累计用量降序（GPU 卡·时优先）");
    // 排序：名称升序
    run(C, 'archAct("sort", {v: "name"})');
    const hName = run(C, 'document.getElementById("drwp").innerHTML');
    ok(hName.indexOf("Alpha 重度训练") < hName.indexOf("Beta 中等用量") && hName.indexOf("Beta 中等用量") < hName.indexOf("Zeta 最近归档"), "按名称升序");
    // 搜索：按标题（不区分大小写）与按 id
    run(C, 'archInput({value: "alpha"})');
    const hQ1 = run(C, 'document.getElementById("drwp").innerHTML');
    has(hQ1, "匹配 1 / 3"); has(hQ1, "Alpha 重度训练"); ok(!hQ1.includes("Beta 中等用量"));
    run(C, 'archInput({value: "PROJ-NEW"})');
    const hQ2 = run(C, 'document.getElementById("drwp").innerHTML');
    has(hQ2, "匹配 1 / 3"); has(hQ2, "Zeta 最近归档"); has(hQ2, "⚠ 1 项未动");
    // 搜索无结果 + 一键清空筛选
    run(C, 'archInput({value: "no-such-project"})');
    const hEmpty = run(C, 'document.getElementById("drwp").innerHTML');
    has(hEmpty, "匹配 0 / 3"); has(hEmpty, "没有匹配「no-such-project」的已归档项目"); has(hEmpty, "清空筛选");
    run(C, 'archAct("clear", {})');
    const hClr = run(C, 'document.getElementById("drwp").innerHTML');
    has(hClr, "共 3 个"); has(hClr, "Alpha 重度训练"); has(hClr, "Zeta 最近归档");
    // 离开抽屉复位筛选/排序/展开状态
    run(C, 'archInput({value: "beta"}); archAct("sort", {v: "name"}); archAct("exp", {p: "proj-mid"})');
    run(C, "RHASH = location.hash; SAVED = history.replaceState; history.replaceState = (s, t, h) => { location.hash = h; }; closeDrw(); history.replaceState = SAVED");
    const hRe = drw(C, "#/archived");
    has(hRe, "共 3 个");
    ok(hRe.indexOf("Zeta 最近归档") < hRe.indexOf("Beta 中等用量"), "重新打开已归档抽屉应复位为默认排序与空搜索");
    // CSS 守卫：.arch-list 与 .arch-row 绝不加 overflow: hidden，防裁切 popConfirm 弹层
    ok(/\.arch-list\s*\{[^}]*overflow:\s*visible/.test(ovHtml), ".arch-list 须保持 overflow: visible 防裁切 popConfirm");
    ok(/\.arch-row\s*\{[^}]*overflow:\s*visible/.test(ovHtml), ".arch-row 须保持 overflow: visible 防裁切 popConfirm");
    ok(!/\.arch-(?:list|row|top|ident)\s*\{[^}]*overflow:\s*hidden/.test(ovHtml), "行容器与列表容器禁设 overflow: hidden");
    // 局部更新守卫：存在 #arch-list 时 archInput 仅局部 patch 列表/计数/清空按钮，不重画 #arch-q（保焦点与光标）
    const patchRes = run(C, `(() => {
      const pane = document.getElementById("drwp");
      const listEl = {innerHTML: ""}, cntEl = {textContent: ""}, clrEl = {hidden: true};
      const origQ = pane.querySelector, origQA = pane.querySelectorAll;
      let qTouched = false;
      pane.querySelector = s => s === "#arch-list" ? listEl : s === "#arch-cnt" ? cntEl : s === "#arch-clr" ? clrEl : s === "#arch-q" ? (qTouched = true, null) : null;
      pane.querySelectorAll = () => [];
      archInput({value: "heavy"});
      pane.querySelector = origQ; pane.querySelectorAll = origQA;
      return {html: listEl.innerHTML, cnt: cntEl.textContent, clrHidden: clrEl.hidden, qTouched};
    })()`);
    ok(!patchRes.qTouched && patchRes.cnt === "匹配 1 / 3" && !patchRes.clrHidden && patchRes.html.includes("Alpha 重度训练"), "archInput 应局部更新列表而不触碰 #arch-q");
  });
  ta("archive", "永久删除要求管理员和当前归档批次的确认", async () => {
    const A = ovCtx(OV, RR, "#/archived"), U = ovCtx(OV, RR, "#/archived");
    run(U, 'ME = {...ME, admin: false, scopes: ["project", "read"], own: ["proj-old"]}');
    has(drw(U, "#/archived"), 'data-pj="r" data-p="proj-old"');
    ok(!drw(U, "#/archived").includes("永久删除"), "普通用户的归档抽屉不应有删除入口");
    has(drw(A, "#/archived"), 'data-pj="d" data-p="proj-old"');
    run(A, 'poll = async () => {}; fetch = async (path, opts) => { globalThis.RESULT = [path, JSON.parse(opts.body)]; return {ok: true, json: async () => ({msg: "已删除"})}; }');
    await run(A, 'pjAct("dgo", "proj-old")');
    ok(!A.RESULT, "未打开浮窗不能提交");
    await run(A, 'pjAct("d", "proj-old")');
    const h = drw(A, "#/archived");
    has(h, "<b>永久删除 Gamma 旧实验</b>");
    has(h, "共享实验文件、用量和审计记录会保留");
    await run(A, 'pjAct("dgo", "proj-old")');
    ok(A.RESULT[0] === "project/delete" && A.RESULT[1].revision === "demo-archive-100");
    const rest = drw(A, "#/archived");
    has(rest, "proj-older"); has(rest, "已删除"); ok(!rest.includes("Gamma 旧实验"));
  });
  ta("archive", "恢复与归档乐观更新并改走 poll，不调 collectNow 且拦截在途旧 poll 回包（#1656）", async () => {
    // 1. 恢复：0ms 从已归档列表消失、显示回执、不调 collectNow、在途旧 poll 不把项目刷回且不覆盖新 ETag，同 generated 下新 D.projects 触发重绘
    const R = ovCtx(OV, RR, "#/archived");
    run(R, `
      CALLED = []; COLLECTED = 0; ETAGS["overview.json"] = '"ov-old"';
      let resolveOld, resolveNew;
      const oldSnap = structuredClone(D);
      const newSnap = {...structuredClone(D), archived: D.archived.filter(e => e.id !== "proj-old"),
        projects: [...D.projects, {id: "proj-old", title: "Gamma 旧实验", alerts: 0}]};
      let ovCall = 0;
      fetch = (url, opts) => {
        CALLED.push(url);
        if (url === "project/restore") return Promise.resolve({ok: true, json: async () => ({msg: "恢复 proj-old：看板接着采集它"})});
        if (url === "overview.json") {
          const idx = ++ovCall;
          return new Promise(res => {
            const make = (body, tag) => ({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null}, json: async () => body});
            if (idx === 1) resolveOld = () => res(make(oldSnap, '"ov-stale"'));
            else resolveNew = () => res(make(newSnap, '"ov-new"'));
          });
        }
        return Promise.resolve({ok: true, status: 200, json: async () => ({})});
      };
      collectNow = () => { COLLECTED++; };
      STALE_POLL = poll();
      FLUSH_OLD = () => resolveOld();
      FLUSH_NEW = () => resolveNew();
    `);
    await run(R, 'pjAct("r", "proj-old")');
    run(R, 'ARCH_UI.open.add("proj-old")');
    run(R, 'RESTORE_P = pjAct("rgo", "proj-old")');
    for (let i = 0; i < 20 && run(R, 'CALLED.filter(u => u === "overview.json").length < 2'); i++) await new Promise(r => setImmediate(r));
    ok(run(R, "COLLECTED === 0"), "恢复不应调用 collectNow");
    ok(run(R, 'CALLED.filter(u => u === "overview.json").length === 2'), "恢复后应立即发起新一轮 poll：" + run(R, "JSON.stringify(CALLED)"));
    ok(!run(R, 'D.archived.some(e => e.id === "proj-old")'), "poll 返回前 D.archived 应立即移除 proj-old");
    ok(!run(R, 'ARCH_UI.open.has("proj-old")'), "恢复后应清理 ARCH_UI.open 中该项");
    const rNow = run(R, 'document.getElementById("drwp").innerHTML');
    has(rNow, "恢复 proj-old：看板接着采集它"); has(rNow, "proj-older"); ok(!rNow.includes("Gamma 旧实验"), "已归档抽屉应立即移除该行");
    run(R, "FLUSH_NEW()"); await run(R, "RESTORE_P");
    has(el(R, "side").innerHTML, "Gamma 旧实验", "同 generated 下新 poll 含恢复项目时应重绘侧栏");
    ok(run(R, 'ETAGS["overview.json"] === \'"ov-new"\''), "新 poll 应写入新 ETag");
    run(R, "FLUSH_OLD()"); await run(R, "STALE_POLL");
    ok(!run(R, 'D.archived.some(e => e.id === "proj-old")'), "在途旧 poll 回包不应把 proj-old 刷回 D.archived");
    ok(run(R, 'ETAGS["overview.json"] === \'"ov-new"\''), "在途旧 poll 回包不应覆盖新 ETag");

    // 2. 归档：立即移除本地 D.projects、删旧 iframe、清 BG、跳至 #/archived 看回执、不调 collectNow、拦截在途旧 poll
    const A = ovCtx(OV, RR, "#/p/proj-b/manage");
    run(A, `
      CALLED = []; COLLECTED = 0; REMOVED = 0; BG = {kind: "p", id: "proj-b"};
      const origPush = history.pushState, origQSA = document.querySelectorAll;
      history.pushState = (st, t, u) => { if (typeof u === "string" && u.startsWith("#")) location.hash = u; return origPush.call(history, st, t, u); };
      document.querySelectorAll = s => s === "#frames iframe" ? [{dataset: {p: "proj-b"}, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] ?? null; }, removeAttribute(k) { delete this.attrs[k]; }, remove() { REMOVED++; }}] : origQSA.call(document, s);
      let resolveOld, resolveNew;
      const oldSnap = structuredClone(D);
      const newSnap = {...structuredClone(D), projects: D.projects.filter(p => p.id !== "proj-b"),
        archived: [{id: "proj-b", title: "Beta 实验", t: D.generated, revision: "r-new", regs: [], skipped: []}, ...D.archived]};
      let ovCall = 0;
      fetch = url => {
        CALLED.push(url);
        if (url === "project/archive") return Promise.resolve({ok: true, json: async () => ({msg: "归档 proj-b：移除了 6 条登记"})});
        if (url === "overview.json") {
          const idx = ++ovCall;
          return new Promise(res => {
            const make = (body, tag) => ({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null}, json: async () => body});
            if (idx === 1) resolveOld = () => res(make(oldSnap, '"ov-a-old"'));
            else resolveNew = () => res(make(newSnap, '"ov-a-new"'));
          });
        }
        return Promise.resolve({ok: true, status: 200, json: async () => ({})});
      };
      collectNow = () => { COLLECTED++; };
      STALE_POLL = poll();
      FLUSH_OLD = () => resolveOld();
      FLUSH_NEW = () => resolveNew();
    `);
    await run(A, 'pjAct("a", "proj-b")');
    run(A, 'ARCH_P = pjAct("ago", "proj-b")');
    for (let i = 0; i < 20 && run(A, 'CALLED.filter(u => u === "overview.json").length < 2'); i++) await new Promise(r => setImmediate(r));
    ok(run(A, "COLLECTED === 0"), "归档不应调用 collectNow");
    ok(run(A, 'CALLED.filter(u => u === "overview.json").length === 2'), "归档后应立即发起新一轮 poll：" + run(A, "JSON.stringify(CALLED)"));
    ok(!run(A, 'D.projects.some(p => p.id === "proj-b")'), "poll 返回前 D.projects 应立即移除 proj-b");
    ok(run(A, "REMOVED === 1"), "归档后应移除旧 iframe");
    ok(run(A, 'location.hash === "#/archived"'), "归档后应跳至已归档抽屉：" + run(A, "location.hash"));
    has(run(A, 'document.getElementById("drwp").innerHTML'), "归档 proj-b：移除了 6 条登记");
    run(A, "FLUSH_OLD()"); await run(A, "STALE_POLL");
    ok(!run(A, 'D.projects.some(p => p.id === "proj-b")'), "在途旧 poll 回包不应把 proj-b 刷回 D.projects");
    run(A, "FLUSH_NEW()"); await run(A, "ARCH_P");
    has(run(A, 'document.getElementById("drwp").innerHTML'), "Beta 实验", "新 poll 返回后已归档抽屉应渲染新归档项");
  });
  t("archive", "恶意快照：已归档的抽屉、归档节、侧栏都转义", () => {
    const E = ovCtx(OVE, RRE), h = drw(E, "#/archived");
    clean(h, "已归档的抽屉"); has(h, "档" + BADESC); has(h, "没" + BADESC); has(h, "/r/" + BADESC);
    const m = drw(E, "#/p/evil/manage"); clean(m, "evil 的归档节"); has(m, "因" + BADESC);
    page(E, "#/"); clean(el(E, "side").innerHTML, "侧栏"); ok(!raw(tips(el(E, "side").innerHTML)), "侧栏悬停没转义");
  });
  t("reg", "交给算力池的清单（#24、#671）：项目抽屉里一行「算力池 · 共享队列」、能撤回；接上卡不搬池里的；池成员能撤", () => {
    const C = ovCtx(OV, RR);
    const h = page(C, "#/p/proj-a/manage"); has(h, "算力池"); has(h, ">共享队列</span>"); has(h, "jobs/p.txt"); has(h, "从算力池撤回");
    ok(!h.includes("等着放到某台"), "池里的清单不再写等着放到某台");
    const i = h.indexOf(">共享队列</span>"); ok(i > 0 && i < h.indexOf("主机清单里没有"), "池里的该排在已不在用的前面");
    run(C, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    ok(!run(C, 'hostPage("srv-a")').includes("jobs/p.txt"), "接上卡不该列池里的清单");
    const U = accCtx(OVU, {...OWNER_ME, pool_member: true}); ok(run(U, 'canUseHost("pool")'), "池成员该能用 pool");
    ok(!run(accCtx(OVU, OWNER_ME), 'canUseHost("pool")'), "不是池成员不该能用 pool");
  });
  t("manage", "项目累计用量展示（#1128/#1131）：总览项目卡展示且守住对齐基线、管理/已归档抽屉与算力池管理员调度表（含普通成员项目）完整展示", () => {
    const ov = structuredClone(OV);
    ov.projects[0].totals = {gpu_h: 142.5, cpu_h: 680.0, jobs: 18, gpu_since: 1790000000, cpu_since: 1792000000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 100.5}, {gpu: "RTX 4090", gpu_h: 42.0}]};
    ov.projects[1].totals = {gpu_h: 0, cpu_h: 0, jobs: 0};
    ov.archived[0].totals = {gpu_h: 36.2, cpu_h: 0.0, jobs: 5, gpu_since: 1789000000, by_gpu: [{gpu: "A100", gpu_h: 36.2}]};
    // 管理员调度表：proj-a 仅挂在 D.projects 验老快照兜底，proj-member 仅在 D.sched.projects（不在 D.projects）验普通成员项目展示
    delete ov.sched.projects[0].totals;
    ov.sched.projects[1].totals = {gpu_h: 68.4, cpu_h: 312.5, jobs: 15, gpu_since: 1790000000, cpu_since: 1790000000, by_gpu: [{gpu: "RTX A6000", gpu_h: 68.4}]};
    ov.colors["proj-member"] = "#1D9E75";
    ov.proj_meta = {
      "proj-a": {title: "Alpha 实验", person: "OWNER"},
      "proj-b": {title: "Beta 实验", person: "OWNER"},
      "proj-member": {title: "Gamma 成员实验", person: "PERSON3"},
    };
    ov.sched.projects.push({
      id: "proj-member", person: "PERSON3", pk: "9c4d2a7e1f08", puse: 9.5, pw: 1, w: 1, use: 9.5,
      cards: 1.0, queued: 1, waiting: 0, wait_avg: 8.0, wait_n: 2, focus: null, paused: null,
      totals: {gpu_h: 96.8, cpu_h: 420.0, jobs: 16, gpu_since: 1790000000, cpu_since: 1791000000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 96.8}]},
    });
    const C = ovCtx(ov, RR);
    const homeHtml = page(C, "#/"); clean(homeHtml, "带累计用量的总览首页");
    has(homeHtml, 'class="prow-tot sm mut nw num"');
    has(homeHtml, "累计 142.5 卡·时 · 680 核·时");
    // 零记录项目（proj-b）若 sched 有非零则回退 sp?.totals；设两者都为 0 时首页不渲染 prow-tot
    const ov0 = structuredClone(ov);
    ov0.projects[1].totals = {gpu_h: 0, cpu_h: 0, jobs: 0};
    ov0.sched.projects[1].totals = {gpu_h: 0, cpu_h: 0, jobs: 0};
    const h0 = page(ovCtx(ov0, RR), "#/");
    const rowB = h0.slice(h0.indexOf('data-pid="proj-b"'));
    ok(!rowB.slice(0, rowB.indexOf('class="card"')).includes("prow-tot"), "无记录项目在总览项目行不应渲染 prow-tot");
    // CSS 守卫：.prow-meta 自适应折行、.prow-share 固定 260px 右对齐（守住 #1124 对齐基线）
    ok(/\.prow-meta\s*\{[^}]*flex:\s*1 1 /.test(ovHtml), ".prow-meta 应支持弹性自适应折行防挤走右侧份额条");
    ok(/\.prow-share\s*\{[^}]*width:\s*260px/.test(ovHtml), ".prow-share 应保持 260px 固定宽度对齐基线");
    const mHtml = drw(C, "#/p/proj-a/manage");
    has(mHtml, "累计用量"); has(mHtml, "142.5 卡·时 / 680 核·时");
    const mTip = tips(mHtml);
    ok(mTip.includes("NVIDIA A100 100.5 卡·时") && mTip.includes("RTX 4090 42 卡·时") && mTip.includes("拼卡按显存与算力主瓶颈"), "管理抽屉悬停应含卡型拆分与拼卡口径");
    const aHtml = drw(C, "#/archived");
    has(aHtml, "累计用量"); has(aHtml, "36.2 卡·时");
    ok(!aHtml.includes("36.2 卡·时 / 0 核·时"), "尚未采到实测 CPU 核·时的历史项目不应误导输出 0 核·时");
    const aTip = tips(aHtml);
    ok(aTip.includes("累计用量：36.2 卡·时（共 5 次任务，CPU 核·时待新任务累计）") && aTip.includes("尚未采到实测 CPU 核·时") && aTip.includes("A100 36.2 卡·时"), "已归档项目缺实测 CPU 时应诚实注明并展示卡型拆分");
    run(C, 'SCH_EXP.add("5a1c0e7d9b2f"); SCH_EXP.add("9c4d2a7e1f08")');
    const pHtml = page(C, "#/pool"); clean(pHtml, "算力池调度表含普通成员累计用量");
    has(pHtml, "累计用量");
    has(pHtml, "142.5 卡·时 / 680 核·时", "老快照兜底 D.projects[].totals 应生效");
    has(pHtml, "68.4 卡·时 / 312.5 核·时");
    has(pHtml, "Gamma 成员实验");
    has(pHtml, "96.8 卡·时 / 420 核·时", "不在 D.projects 内的普通成员项目应经 p.totals 正常展示而非 —");
  });
  t("manage", "算力池调度表人头行汇总累计用量（#1134）：折叠态展示多项目汇总与合并卡型提示、6/7 列对齐、空桶脏字段不污染 since", () => {
    const ov = structuredClone(OV);
    // OWNER 名下 3 个项目：proj-a 仅在 D.projects（验老快照兜底），proj-b 在 sched.projects（同名卡型 A100 累加 + 4090），proj-zero 为带脏 since/by_gpu 的零桶
    ov.projects[0].totals = {gpu_h: 142.5, cpu_h: 680.0, jobs: 18, gpu_since: 1790000000, cpu_since: 1792000000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 100.5}, {gpu: "RTX 4090", gpu_h: 42.0}]};
    delete ov.sched.projects[0].totals;
    ov.sched.projects[1].totals = {gpu_h: 68.4, cpu_h: 312.5, jobs: 15, gpu_since: 1789000000, cpu_since: 1791000000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 20.0}, {gpu: "RTX A6000", gpu_h: 48.4}]};
    ov.colors["proj-zero"] = "#D85A30";
    ov.colors["proj-single"] = "#1D9E75";
    ov.colors["proj-none"] = "#378ADD";
    ov.proj_meta = {
      "proj-a": {title: "Alpha 实验", person: "OWNER"},
      "proj-b": {title: "Beta 实验", person: "OWNER"},
      "proj-zero": {title: "Zero 空项目", person: "OWNER"},
      "proj-single": {title: "单项目成员实验", person: "PERSON3"},
      "proj-none": {title: "无数据成员实验", person: "PERSON4"},
    };
    ov.sched.projects.push(
      {id: "proj-zero", person: "OWNER", pk: "5a1c0e7d9b2f", puse: 22.1, pw: 1, w: 1, use: 0, cards: 0, queued: 0, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null,
       totals: {gpu_h: 0, cpu_h: 0, jobs: 0, gpu_since: 1700000000, cpu_since: 1700000000, by_gpu: [{gpu: "DIRTY_GPU", gpu_h: 99}]}},
      {id: "proj-single", person: "PERSON3", pk: "9c4d2a7e1f08", puse: 9.5, pw: 1, w: 1, use: 9.5, cards: 1, queued: 0, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null,
       totals: {gpu_h: 96.8, cpu_h: 420.0, jobs: 16, gpu_since: 1790500000, cpu_since: 1791500000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 96.8}]}},
      {id: "proj-none", person: "PERSON4", pk: "3b7e1c2a9d04", puse: 0, pw: 1, w: 1, use: 0, cards: 0, queued: 0, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null}
    );
    const colSum = tr => [...tr.matchAll(/<t[hd]\b([^>]*)>/g)].reduce((s, m) => s + Number((m[1].match(/colspan="(\d+)"/) || [])[1] || 1), 0);
    const checkCols = (html, expectN, tag) => {
      const tbl = html.slice(html.indexOf('<table class="schtbl">'), html.indexOf("</table>", html.indexOf('<table class="schtbl">')));
      const cg = (tbl.match(/<colgroup>[\s\S]*?<\/colgroup>/) || [""])[0];
      const colN = (cg.match(/<col\b/g) || []).length;
      ok(colN === expectN, `${tag} <colgroup> 应含 ${expectN} 个 <col>，实得 ${colN}`);
      const hd = (tbl.match(/<tr class="m-hd">[\s\S]*?<\/tr>/) || [""])[0];
      ok(colSum(hd) === expectN, `${tag} 表头应为 ${expectN} 列，实得 ${colSum(hd)}`);
      const pps = tbl.match(/<tr class="sch-pp[^"]*"[\s\S]*?<\/tr>/g) || [];
      ok(pps.length === 3, `${tag} 应有 3 个成员折叠人头行，实得 ${pps.length}`);
      for (const tr of pps) ok(colSum(tr) === expectN, `${tag} 人头行列宽总和应等于表头 ${expectN}，实得 ${colSum(tr)}：${tr}`);
      return pps;
    };
    // 1. 有写权限管理员（edit=true，7 列），保持默认折叠态（不展开 SCH_EXP）
    const C = ovCtx(ov, RR);
    const h7 = page(C, "#/pool"); clean(h7, "折叠态调度表（7 列）");
    const pps7 = checkCols(h7, 7, "有编辑列");
    // 顶部标题栏不再铺放全员「按人轮流/按份额轮流」罗列；无优先/暂停时仅留「调度 ?」
    ok(!h7.includes("按人轮流（") && !h7.includes("按份额轮流（"), "调度卡顶部不应铺放冗长的全员项目罗列");
    const ovPlain = structuredClone(ov);
    for (const p of ovPlain.sched.projects) { p.focus = null; p.paused = null; }
    const hPlain = run(ovCtx(ovPlain, RR), "schedCard()");
    const hdPlain = (hPlain.match(/<div class="chd wrap">[\s\S]*?<\/div>/) || [""])[0];
    ok(!hdPlain.includes("OWNER") && !hdPlain.includes("Alpha 实验") && !hdPlain.includes("优先：") && !hdPlain.includes("暂停中："), "常规无优先/暂停时调度卡标题栏应干净只留调度与帮助图标：" + hdPlain);
    // 展开/收起前后按钮文本严格不变（仅切换 aria-expanded 与 tr.sch-pp.open）
    const togText = tr => text((tr.match(/<button[^>]*class="sch-tog[^>]*>[\s\S]*?<\/button>/) || [""])[0]).trim();
    const rowOwner = pps7.find(r => r.includes("OWNER"));
    const rowSingle = pps7.find(r => r.includes("PERSON3"));
    const rowNone = pps7.find(r => r.includes("PERSON4"));
    const ownerTogFold = togText(rowOwner);
    ok(ownerTogFold === "3 项 ▾", "折叠态按钮文案应为紧凑定宽格式，实得：" + ownerTogFold);
    run(C, 'schedGrpToggle("5a1c0e7d9b2f")');
    const h7Open = el(C, "view").innerHTML;
    const pps7Open = checkCols(h7Open, 7, "展开态有编辑列");
    const rowOwnerOpen = pps7Open.find(r => r.includes("OWNER"));
    ok(rowOwnerOpen.includes('class="sch-pp open"') && rowOwnerOpen.includes('aria-expanded="true"'), "展开后人头行应带 open 类与 aria-expanded=true");
    ok(togText(rowOwnerOpen) === ownerTogFold, `展开前后按钮文本应完全一致防抖动：${ownerTogFold} vs ${togText(rowOwnerOpen)}`);
    run(C, "SCH_EXP.clear()");
    has(rowOwner, "210.9 卡·时 / 992.5 核·时", "OWNER 人头行应汇总多项目卡·时与核·时");
    const ownerTip = tips(rowOwner);
    ok(ownerTip.includes("共 33 次任务"), "OWNER 人头行悬停应汇总任务数：" + ownerTip);
    ok(ownerTip.includes("NVIDIA A100 120.5 卡·时 · RTX A6000 48.4 卡·时 · RTX 4090 42 卡·时"), "by_gpu 应按同名累加并降序排列：" + ownerTip);
    ok(!ownerTip.includes("DIRTY_GPU") && !ownerTip.includes("2023-"), "空桶脏字段不得污染 by_gpu 与 since：" + ownerTip);
    has(ownerTip, run(C, "fmtUsageDay(1789000000)"), "gpu_since 应取有效项最早日期");
    has(ownerTip, run(C, "fmtUsageDay(1791000000)"), "cpu_since 应取有效项最早日期");
    has(rowSingle, "96.8 卡·时 / 420 核·时", "单项目成员人头行应直接展示其累计用量");
    ok(!rowNone.includes("proj-tot") && rowNone.includes('<span class="mut">—</span>'), "全部无 totals 的成员人头行应展示 —");
    // 2. 无写权限/离线视图（edit=false，6 列）
    const F = mkCtx(ovSrc, ov, {hash: "#/pool", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)");
    const h6 = el(F, "view").innerHTML; clean(h6, "折叠态调度表（6 列只读）");
    checkCols(h6, 6, "无编辑列");
    // 3. sumProjectTotals / projTotalsHtml / projTotalsTip 边界单测与移动端 CSS 守卫
    ok(run(C, "sumProjectTotals([null, undefined, 42, []])") === null, "全无效项应返回 null");
    const z = run(C, 'JSON.stringify(sumProjectTotals([{gpu_h: 0, cpu_h: 0, jobs: 0, gpu_since: 1700000000, cpu_since: 1700000000, by_gpu: [{gpu: "X", gpu_h: 3}]}]))');
    ok(z === JSON.stringify({gpu_h: 0, cpu_h: 0, jobs: 0, by_gpu: [], gpu_since: null, cpu_since: null}), "全空桶应返回干净零对象：" + z);
    // 仅有历史卡·时、尚未采到实测 CPU（cpu_h=0, cpu_since=null）：单项目与跨项目汇总均只显示卡·时、不显示 0 核·时
    const legacyGrp = run(C, 'sumProjectTotals([{gpu_h: 1000, cpu_h: 0, jobs: 10, gpu_since: 1789000000, by_gpu: [{gpu: "A100", gpu_h: 1000}]}, {gpu_h: 172, cpu_h: 0, jobs: 4, gpu_since: 1790000000, by_gpu: [{gpu: "A100", gpu_h: 172}]}])');
    ok(legacyGrp && legacyGrp.cpu_since === null && legacyGrp.cpu_h === 0 && legacyGrp.gpu_h === 1172, "全组无实测 CPU 汇总应保持 cpu_since=null：" + JSON.stringify(legacyGrp));
    const legacyHtml = run(C, `projTotalsHtml(${JSON.stringify(legacyGrp)}, {sep: " / ", cls: "proj-tot num", empty: "—"})`);
    has(legacyHtml, ">1172 卡·时</span>", "未采到实测 CPU 时只应显示卡·时");
    ok(!legacyHtml.includes("0 核·时"), "未采到实测 CPU 时不应出现误导性的 0 核·时：" + legacyHtml);
    const legacyTip = run(C, `projTotalsTip(${JSON.stringify(legacyGrp)})`);
    has(legacyTip, "累计用量：1172 卡·时（共 14 次任务，CPU 核·时待新任务累计）");
    has(legacyTip, "尚未采到实测 CPU 核·时，历史旧行不按峰值伪造");
    // 已采到实测 0 核·时（cpu_h=0, cpu_since=<ts>）：hasCpu=true，仍完整显示 0 核·时
    const zeroCpuHtml = run(C, 'projTotalsHtml({gpu_h: 12.5, cpu_h: 0, jobs: 2, gpu_since: 1790000000, cpu_since: 1790000000}, {sep: " / ", cls: "proj-tot num", empty: "—"})');
    has(zeroCpuHtml, ">12.5 卡·时 / 0 核·时</span>", "已采到实测 0 核·时应仍显示 0 核·时");
    const zeroCpuTip = run(C, 'projTotalsTip({gpu_h: 12.5, cpu_h: 0, jobs: 2, gpu_since: 1790000000, cpu_since: 1790000000})');
    has(zeroCpuTip, "累计用量：12.5 卡·时 · 0 核·时（共 2 次任务）");
    ok(!zeroCpuTip.includes("CPU 核·时待新任务累计"), "已采到实测 CPU 起点时不应提示待新任务累计");
    ok(/\.schtbl\s*\{[^}]*table-layout:\s*fixed/.test(ovHtml), "桌面端 .schtbl 应启用 table-layout: fixed 防止展开/收起列抖动");
    const cssNum = re => Number((ovHtml.match(re) || [])[1] || 0);
    const tblMinW = cssNum(/\.schtbl\s*\{[^}]*min-width:\s*(\d+)px/);
    const colPcts = Object.fromEntries(["who", "w", "bar", "now", "wait", "tot", "act"].map(k => [k, cssNum(new RegExp(`\\.schtbl col\\.sch-c-${k}\\s*\\{\\s*width:\\s*(\\d+)%`))]));
    const sumPct = Object.values(colPcts).reduce((a, b) => a + b, 0);
    ok(sumPct === 100 && colPcts.who >= 18 && colPcts.who <= 22 && colPcts.act >= 14 && colPcts.act <= 16 && colPcts.tot >= 15 && colPcts.now >= 12 && colPcts.bar >= 19,
      `调度表桌面 7 列百分比应均衡合计 100%（操作列留足 ≥14% 防按钮裁切、累计用量 ≥15% 防折行），实得：${JSON.stringify(colPcts)} sum=${sumPct}`);
    ok(/\.schtbl \.proj-tot\s*\{\s*white-space:\s*nowrap/.test(ovHtml), "桌面端调度表累计用量应保持单行不折行");
    ok(cssNum(/\.pm-row\s*\{[^}]*grid-template-columns:\s*(\d+)px/) >= 176, "成员实时用量名列桌面宽应 ≥176px 避免常见短姓名被截断");
    ok(!h7.includes("排队 2 · 2 个在等"), "展开子项目行此刻列不得重复拼接排队与在等");
    ok(tblMinW >= 660 && tblMinW <= 760, `调度表最小宽应落在 660–760px 兼顾 1020–1440px 桌面视口不裁断，实得 ${tblMinW}px`);
    ok(/\.schtbl th,\s*\.schtbl td\s*\{\s*padding:\s*7px 11px/.test(ovHtml), "桌面端调度表应具备舒适列内边距");
    ok(/\.schtbl th \+ th,\s*\.schtbl td \+ td\s*\{\s*border-left:\s*1px solid/.test(ovHtml), "桌面端调度表应具备柔和细竖分隔线区分列边界");
    const deskTogCss = (ovHtml.match(/\.sch-tog\s*\{[^}]*\}/) || [""])[0];
    ok(deskTogCss && !deskTogCss.includes("margin-left: auto"), "桌面端 .sch-tog 不应再右甩撞击权重列：" + deskTogCss);
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.schtbl th \+ th,\s*\.schtbl td \+ td\s*\{\s*border-left:\s*0/.test(ovHtml), "窄屏应清掉调度表列间竖线");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.sch-tog\s*\{\s*margin-left:\s*auto/.test(ovHtml), "窄屏 .sch-tog 应维持右对齐");
    ok(/\.schtbl \.wcap-c\s*\{\s*padding:\s*2px 3px/.test(ovHtml), "调度表子行紧凑权重胶囊应压缩横向内边距防溢出");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.schtbl\s*\{[^}]*table-layout:\s*auto;\s*min-width:\s*0/.test(ovHtml), "窄屏 .schtbl 应重置 table-layout 与 min-width 不破坏卡片化布局");
    ok(/\.schtbl tr\.sch-pp > td:nth-child\(5\)\[data-label\]::before\s*\{[^}]*content:\s*attr\(data-label\)/.test(ovHtml), "窄屏人头行平均等列应使用 attr(data-label) 前缀标签");
    ok(/\.schtbl tr\.sch-pp > td:nth-child\(6\)\[data-label\]::before\s*\{[^}]*content:\s*attr\(data-label\)/.test(ovHtml), "窄屏人头行累计用量列应使用 attr(data-label) 前缀标签");
    has(h7, 'data-label="平均等"', "人头行平均等列应带 data-label");
    has(h7, 'data-label="累计用量"', "人头行累计用量列应带 data-label");
    ok(!h7.includes('colspan="2"'), "人头行应还原独立平均等列，不再用 colspan=2 合并");
    // 4. #1151 人头行加权平均等待：proj-a(12.5m × 3) + proj-a2(2.5m × 1) = (37.5 + 2.5)/4 = 10m；无样本显示 —
    const ovWait = structuredClone(ov);
    ovWait.sched.projects[1].wait_avg = 2.5;
    ovWait.sched.projects[1].wait_n = 1;
    const hWait = run(ovCtx(ovWait, RR), "SCH_EXP.clear(); schedCard()");
    const ppsW = hWait.match(/<tr class="sch-pp[^"]*"[\s\S]*?<\/tr>/g) || [];
    const rOwnW = ppsW.find(r => r.includes("OWNER")) || "";
    const rNoneW = ppsW.find(r => r.includes("PERSON4")) || "";
    has(rOwnW, run(C, "dur(10 * 60)"), "OWNER 人头行平均等应为加权平均 (12.5*3 + 2.5*1)/4 = 10 分钟");
    has(tips(rOwnW), "共 33 次任务", "累计用量悬停仍完整");
    has(tips(rOwnW), "近 1 天开始的 4 个任务", "平均等悬停应标明汇总任务总数");
    ok(rNoneW && !rNoneW.includes("近 1 天开始的"), "无等待样本的人头行不应输出平均等悬停");
  });
  t("manage", "管理员从调度表打开其他成员项目页（#1142）：链接复用 visibleProject、顶栏归属徽章与隐藏管理按钮、直达 /manage 只读兜底、普通用户零越权链接", () => {
    const ov = structuredClone(OV);
    ov.colors["proj-member"] = "#1D9E75";
    ov.proj_meta = {
      "proj-a": {title: "Alpha 实验", person: "OWNER"},
      "proj-b": {title: "Beta 实验", person: "OWNER"},
      "proj-member": {title: "Gamma 成员实验", person: "PERSON3"},
    };
    ov.sched.projects.push({
      id: "proj-member", person: "PERSON3", pk: "9c4d2a7e1f08", puse: 9.5, pw: 1, w: 1, use: 9.5,
      cards: 1.0, queued: 1, waiting: 0, wait_avg: 8.0, wait_n: 2, focus: null, paused: null,
      totals: {gpu_h: 96.8, cpu_h: 420.0, jobs: 16, gpu_since: 1790000000, cpu_since: 1791000000, by_gpu: [{gpu: "NVIDIA A100", gpu_h: 96.8}]},
    });
    const C = ovCtx(ov, RR);
    run(C, 'SCH_EXP.add("9c4d2a7e1f08")');
    const poolHtml = page(C, "#/pool"); clean(poolHtml, "管理员调度表他人项目链接");
    has(poolHtml, 'class="sch-proj-nm ell" href="#/p/proj-member"', "管理员调度表他人可见项目应渲染可点击链接");
    // 打开他人项目页（#1750 PR-2）：iframe 正常载入，顶栏显示 proj_meta 标题 + 配色点 + 只读排障徽章 + 面包屑含算力池 + 隐藏立即采集 + 保留管理员「管理」抽屉（用于更改归属）
    page(C, "#/p/proj-member");
    const topHtml = el(C, "top").innerHTML; clean(topHtml, "管理员打开他人项目顶栏");
    has(topHtml, ">Gamma 成员实验</h1>", "他人项目顶栏应优先展示 proj_meta 标题而非裸 ID");
    has(topHtml, "PERSON3 · 他人项目 · 只读排障", "他人项目顶栏应展示清晰只读排障徽章");
    has(topHtml, 'href="#/pool"', "他人项目顶栏面包屑应含算力池返回");
    has(topHtml, 'class="pcol-dot"', "他人项目顶栏应展示项目配色点");
    ok(!topHtml.includes("data-now"), "管理员打开他人项目不得显示立即采集写按钮");
    has(topHtml, 'data-drw="#/p/proj-member/manage"', "管理员在他人项目顶栏应保留「管理」抽屉入口（仅生命周期操作）");
    ok(C.document.title === "Gamma 成员实验 · labmon", "document.title 应与标题一致：" + C.document.title);
    ok(run(C, 'FRAME === "proj-member" && document.getElementById("frames").children.some(f => f.dataset.p === "proj-member" && f.src === "p/proj-member/")'), "他人项目应正常挂载 iframe");
    // 直达 #/p/proj-member/manage：只读排障生命周期管理抽屉，不显示常规写操作
    const dHtml = drw(C, "#/p/proj-member/manage"); clean(dHtml, "他人项目只读管理抽屉");
    has(dHtml, "Gamma 成员实验"); has(dHtml, "只读排障 · 生命周期管理"); has(dHtml, "PERSON3");
    has(dHtml, "96.8 卡·时 / 420 核·时");
    ok(!dHtml.includes("看板服务里没有这个项目"), "直达他人项目 /manage 不得误报看板服务里没有这个项目");
    ok(!dHtml.includes('data-pj="a"'), "他人项目 /manage 不得显示归档按钮");
    ok(run(C, 'dBackLabel("#/p/proj-member/manage")') === "Gamma 成员实验", "抽屉返回标签应优先取 proj_meta 标题");
    // 记录页跳转与项目列复用 visibleProject
    ok(run(C, 'recDest({kind: "sched", msg: "x", project: "proj-member"})') === "#/p/proj-member", "记录页他人可见项目行应可跳项目页");
    has(run(C, 'recList([{t: D.generated - 60, kind: "sched", msg: "调整权重", project: "proj-member"}])'), 'href="#/p/proj-member"');
    // 普通用户视角：严禁渲染他人项目链接且无法打开他人项目页
    const ovu = structuredClone(OVU);
    ovu.sched.projects.push({id: "proj-member", person: "PERSON3", pk: "9c4d2a7e1f08", puse: 9.5, pw: 1, w: 1, use: 9.5, cards: 1, queued: 0, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null});
    const U = accCtx(ovu, OWNER_ME);
    ok(!run(U, "schedCard()").includes('href="#/p/proj-member"'), "普通用户调度表绝不可渲染他人项目链接");
    ok(!run(U, 'visibleProject("proj-member")'), "普通用户对他人项目 visibleProject 必须为 false");
    const denyHtml = page(U, "#/p/proj-member");
    has(denyHtml, "看板上没有这个项目，或你的账号无权查看");
  });
  t("manage", "#1241 项目配置里程碑升级为共用可拖动时间轴（points 模式拖拽改日期保留时刻、键盘微调、点空白新增与只读拦截）", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const sc = cfSec(drw(O, "#/p/proj-a/manage"));
    clean(sc, "#1241 项目里程碑可拖动时间轴");
    has(sc, 'data-ax="proj-markers"'); has(sc, 'data-ax-now'); has(sc, 'data-ax-thumb="0"'); has(sc, 'data-ax-thumb="1"');
    has(sc, "can-add", "可写项目应支持点击时间轴空白处快速新增里程碑");

    const res = run(O, `(() => {
      const m0 = D.projects[0].cfg.markers[0], m1 = D.projects[0].cfg.markers[1];
      const orig1 = cfDate(m1);
      const lo = cfTs("2026-11-01"), hi = cfTs("2026-11-21");
      const mkNode = (attrs = {}) => {
        const n = document.createElement("div");
        for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
        n.getBoundingClientRect = () => ({left: 0, top: 0, width: 400, height: 56, right: 400, bottom: 56});
        return n;
      };
      const root = mkNode({"data-ax": "proj-markers", "data-p": "proj-a", "data-lo": String(lo), "data-hi": String(hi)});
      const track = mkNode({"data-ax-track": ""});
      const t1 = mkNode({"data-ax-thumb": "1"});
      root.querySelector = s => (s === "[data-ax-track]" ? track : s === '[data-ax-thumb="1"]' ? t1 : null);
      t1.closest = s => (s === "[data-ax]" ? root : s === "[data-ax-track]" ? track : s === "[data-ax-thumb]" ? t1 : null);
      track.closest = s => (s === "[data-ax]" ? root : s === "[data-ax-track]" ? track : null);
      const fireEv = (type, target, extra = {}) => {
        let stop = false;
        const ev = {type, target, pointerId: 2, button: 0, preventDefault() {}, stopImmediatePropagation() { stop = true; }, ...extra};
        for (const cap of [true, false]) for (const l of document.on[type] || []) if (l.cap === cap && !stop) l.fn(ev);
      };
      // 1) 将带 12:00 时刻的第 2 个里程碑（原 2026-11-15 12:00）拖到 50% 处（2026-11-11）并保留 12:00
      fireEv("pointerdown", t1, {clientX: 280});
      fireEv("pointermove", t1, {clientX: 200});
      fireEv("pointerup", t1, {clientX: 200});
      const afterDrag = CFE["proj-a"]?.v?.markers?.[1]?.date;
      // 2) 键盘在里程碑 1 按 ArrowRight 推进 1 天（仍保留 12:00）
      fireEv("keydown", t1, {key: "ArrowRight"});
      const afterKey = CFE["proj-a"]?.v?.markers?.[1]?.date;
      // 3) 点击轨道空白处（75% -> 2026-11-16）快速新增一个未命名里程碑，再拖动它验证松手前 ax-pt-lbl 与 ax-pt-sub 同步刷新
      const nBefore = CFE["proj-a"]?.v?.markers?.length;
      fireEv("pointerdown", track, {clientX: 300});
      const nAfter = CFE["proj-a"]?.v?.markers?.length;
      const newIdx = nAfter - 1;
      const addedDate = CFE["proj-a"]?.v?.markers?.[newIdx]?.date;
      const tNew = mkNode({"data-ax-thumb": String(newIdx), "data-ax-auto-lbl": "1"});
      const newLbl = mkNode({"data-ax-plbl": ""}); newLbl.textContent = "11-16";
      const newSub = mkNode({"data-ax-psub": ""}); newSub.textContent = "11-16";
      const t1Lbl = mkNode({"data-ax-plbl": ""}); t1Lbl.textContent = "投稿截止";
      const t1Sub = mkNode({"data-ax-psub": ""}); t1Sub.textContent = "11-12";
      tNew.querySelector = s => (s === "[data-ax-plbl]" ? newLbl : s === "[data-ax-psub]" ? newSub : null);
      t1.querySelector = s => (s === "[data-ax-plbl]" ? t1Lbl : s === "[data-ax-psub]" ? t1Sub : null);
      tNew.closest = s => (s === "[data-ax]" ? root : s === "[data-ax-track]" ? track : s === "[data-ax-thumb]" ? tNew : null);
      const wrapEl = mkNode({"data-ax-wrap": ""});
      root.querySelector = s => (
        s === "[data-ax-track]" ? track
        : s === "[data-ax-wrap]" ? wrapEl
        : s === '[data-ax-thumb="1"]' ? t1
        : s === '[data-ax-thumb="' + newIdx + '"]' ? tNew : null
      );
      fireEv("pointerdown", tNew, {clientX: 300});
      fireEv("pointermove", tNew, {clientX: 260}); // 65% -> 2026-11-14
      const midAutoLbl = newLbl.textContent, midAutoSub = newSub.textContent;
      fireEv("pointerup", tNew, {clientX: 260});
      // 已命名里程碑拖拽期间保留自定义名不被日期覆写
      fireEv("pointerdown", t1, {clientX: 220});
      fireEv("pointermove", t1, {clientX: 240});
      const namedLbl = t1Lbl.textContent, namedSub = t1Sub.textContent;
      fireEv("pointerup", t1, {clientX: 240});
      return {orig1, afterDrag, afterKey, nBefore, nAfter, addedDate, midAutoLbl, midAutoSub, namedLbl, namedSub};
    })()`);
    ok(res.orig1.endsWith(" 12:00"), "基线里程碑 1 应带 12:00 时刻：" + res.orig1);
    ok(res.afterDrag === "2026-11-11 12:00", "拖拽改日期必须按天吸附并保留原有时刻：" + res.afterDrag);
    ok(res.afterKey === "2026-11-12 12:00", "键盘 ArrowRight 应推进 1 天并保留时刻：" + res.afterKey);
    ok(res.nAfter === res.nBefore + 1 && res.addedDate === "2026-11-16", "点击轨道空白处应在对应日期新增里程碑：" + JSON.stringify(res));
    ok(res.midAutoLbl === "11-14" && res.midAutoSub === "11-14", "未命名里程碑拖拽期间 ax-pt-lbl 应与 ax-pt-sub 实时同步：" + JSON.stringify(res));
    ok(res.namedLbl === "投稿截止" && res.namedSub === "11-13", "已命名里程碑拖拽期间应保留自定义名称：" + JSON.stringify(res));

    // 只读态：渲染禁用态、无 can-add 且点击/拖拽不写入草稿
    const RO = mkCtx(ovSrc, OV, {filename: "overview.js", protocol: "file:"});
    RO.RR = RR;
    const roSc = cfSec(drw(RO, "#/p/proj-a/manage"));
    has(roSc, 'data-ax="proj-markers"');
    has(roSc, "is-dis", "只读模式下里程碑时间轴应标为禁用态");
    ok(!roSc.includes("can-add"), "只读模式下绝不可开放点击空白处新增里程碑");

    // R1 P2 回归：夏令时跳时/回拨日（春季 2026-03-07 +1d/+7d，秋季 2026-11-01 -1d/-7d）纯日历步进不跳日不卡死
    const dstRes = run(O, `(() => {
      const s0 = cfTs("2026-03-07"), s1 = cfMarkerStepDay(s0, 1, "2026-03-07"), s7 = cfMarkerStepDay(s0, 7, "2026-03-07");
      const f0 = cfTs("2026-11-01"), f1 = cfMarkerStepDay(f0, -1, "2026-11-01"), f7 = cfMarkerStepDay(f0, -7, "2026-11-01");
      const hm0 = cfTs("2026-03-07 12:00"), hm1 = cfMarkerStepDay(hm0, 1, "2026-03-07 12:00");
      return {
        s1: cfDayStr(s1), s7: cfDayStr(s7), f1: cfDayStr(f1), f7: cfDayStr(f7),
        hm1: cfDate({ts: hm1}),
      };
    })()`);
    ok(dstRes.s1 === "2026-03-08" && dstRes.s7 === "2026-03-14", "春季夏令时步进必须精确落日：" + JSON.stringify(dstRes));
    ok(dstRes.f1 === "2026-10-31" && dstRes.f7 === "2026-10-25", "秋季夏令时回退必须精确落日：" + JSON.stringify(dstRes));
    ok(dstRes.hm1 === "2026-03-08 12:00", "带时刻里程碑跨夏令时步进应保留原时刻：" + JSON.stringify(dstRes));
    run(O, "CFE = Object.create(null)");
  });

  ta("manage", "#1664 A→B 切页顶栏不串 A 状态，A 保存配置切 B 不串回执且不误采 B", async () => {
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", hash: "#/p/proj-a"});
    run(C, `
      COLLECT_CALLS = [];
      FRAMES_MAP = {
        "proj-a": {
          dataset: {p: "proj-a"},
          hidden: false,
          attrs: {},
          setAttribute(k, v) { this.attrs[k] = String(v); },
          getAttribute(k) { return this.attrs[k] ?? null; },
          removeAttribute(k) { delete this.attrs[k]; },
          contentWindow: {
            embedState: () => ({now: ${NOW - 600}, offline: "A 离线告警", busy: true}),
            collectNow: fresh => { COLLECT_CALLS.push(["proj-a", !!fresh]); },
            setActive() {}, drawTimeline() {},
          },
        },
        "proj-b": {
          dataset: {p: "proj-b"},
          hidden: true,
          attrs: {},
          setAttribute(k, v) { this.attrs[k] = String(v); },
          getAttribute(k) { return this.attrs[k] ?? null; },
          removeAttribute(k) { delete this.attrs[k]; },
          contentWindow: {
            embedState: () => ({now: ${NOW - 180}, offline: null, busy: false}),
            collectNow: fresh => { COLLECT_CALLS.push(["proj-b", !!fresh]); },
            setActive() {}, drawTimeline() {},
          },
        },
      };
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? Object.values(FRAMES_MAP) : origQsa(s);
      document.getElementById("frames").children = Object.values(FRAMES_MAP);
      FRAME = "proj-a";
    `);
    // 1. A→已缓存 B：顶栏立刻切为 B 的时间，不含 A 的离线告警与忙态
    const htmlB = page(C, "#/p/proj-b");
    ok(!htmlB.includes("A 离线告警"), "切到已缓存 B 时顶栏不得串出 A 的离线提示");
    has(htmlB, run(C, `tsHM(${NOW - 180})`), "切到已缓存 B 时顶栏应显示 B 的更新时间");
    // 2. B→未缓存 C：frameState(r.id) 返回 null，回落全局 D.generated，绝不串 A/B
    const htmlC = page(C, "#/p/proj-c");
    ok(!htmlC.includes("A 离线告警") && !htmlC.includes(run(C, `tsHM(${NOW - 180})`)), "切到未缓存项目时顶栏不得串旧项目状态");

    // 3. 在 A 发起保存配置，请求未决时切到 B，回包后回执只归 A、编辑 B 不清 A 回执、且只定向唤醒 proj-a 采集不误采 proj-b
    page(C, "#/p/proj-a/manage");
    run(C, `
      CFE = Object.create(null); CFMSG = null;
      SAVE_RESOLVE = null;
      const origCollect = collectNow;
      collectNow = (fresh, pid) => { COLLECT_CALLS.push(["call", pid ?? null, !!fresh]); return origCollect(fresh, pid); };
      fetch = (u, o) => {
        if (u === "project/config") return new Promise(resolve => { SAVE_RESOLVE = resolve; });
        if (String(u).startsWith("collect?async=1")) return Promise.resolve({ok: true, status: 202, json: async () => ({state: "done"})});
        if (u === "overview.json") return Promise.resolve({ok: true, status: 304, headers: {get: () => null}, json: async () => null});
        return new Promise(() => {});
      };
      cfgInput({dataset: {cf: "title", p: "proj-a"}, value: "Alpha 新名"}, "input");
      SAVE_PROM = cfgAct("save", "proj-a");
    `);
    page(C, "#/p/proj-b/manage");
    run(C, `SAVE_RESOLVE({ok: true, status: 200, json: async () => ({msg: "已保存 proj-a 的配置"})})`);
    await run(C, "SAVE_PROM");
    const drwB = run(C, 'document.getElementById("drwp").innerHTML');
    ok(!drwB.includes("已保存 proj-a 的配置"), "在 A 保存后切到 B，B 的管理抽屉不得显示 A 的回执");
    run(C, `cfgInput({dataset: {cf: "title", p: "proj-b"}, value: "Beta 临时编辑"}, "input")`);
    const drwA = drw(C, "#/p/proj-a/manage");
    has(drwA, "已保存 proj-a 的配置", "编辑 B 的草稿不得清除 A 的保存回执");
    const calls = run(C, "COLLECT_CALLS");
    ok(calls.some(x => x[0] === "proj-a" && x[1] === true), "保存 A 配置后应定向唤醒 proj-a 的采集：" + JSON.stringify(calls));
    ok(!calls.some(x => x[0] === "proj-b"), "保存 A 配置后绝不得误采 proj-b：" + JSON.stringify(calls));

    // 4. 普通用户无全局 canWrite() 且目标 iframe 未挂载时，定向发 p/proj-a/collect 而不碰 proj-b
    const U = mkCtx(ovSrc, OVU, {filename: "overview.js", hash: "#/p/proj-b", me: {name: "alice", role: "user", admin: false, write: true, own: ["proj-a", "proj-b"], account: true}});
    run(U, `
      U_FETCH = []; B_CALLED = 0; FRAME = "proj-b";
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? [{dataset: {p: "proj-b"}, contentWindow: {collectNow() { B_CALLED++; }}}] : origQsa(s);
      fetch = u => {
        U_FETCH.push(u);
        if (u === "overview.json") return Promise.resolve({ok: true, status: 304, headers: {get: () => null}, json: async () => null});
        return Promise.resolve({ok: true, status: 202, json: async () => ({state: "collecting"})});
      };
    `);
    await run(U, `collectNow(true, "proj-a")`);
    ok(run(U, "B_CALLED === 0"), "普通用户定向采 proj-a 时绝不得触发当前 proj-b 的采集");
    ok(run(U, `U_FETCH.some(u => u === "p/proj-a/collect?async=1&fresh=1")`), "目标 iframe 未挂载时应定向发 p/proj-a/collect");
  });
};
