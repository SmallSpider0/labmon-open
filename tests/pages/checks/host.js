// 主机页、资源与读写/配额/本地盘、告警、whenPick、保活看门狗与独立主机（#114）检查。
"use strict";

module.exports = function register(ctx) {
  const {path, W, ok, t, ta, BAD, tips, clean, has, pgSrc, ovHtml, OV, OVE, OVS, OVU, ADMIN_ME, USER_ME, OWNER_ME, accCtx, PJ, RR, RRE, NOW, H, mkCtx, run, leak, ovCtx, el, drw, clickOn, page, O} = ctx;

  t("overview", "看板重启瞬断仅暂缓连接提示，宽限结束照常显示", () => {
    const h = {id: "a", label: "a", error: "ssh 失败（退出码 255）", health: {state: "suspect", deploy_grace: true}};
    ok(!run(O, `alertsOf(${JSON.stringify(h)})`).length);
    ok(run(O, `hostState(${JSON.stringify(h)}).cls`) === "b-mute");
    delete h.health.deploy_grace;
    has(run(O, `alertsOf(${JSON.stringify(h)})[0].msg`), "连不上");
  });
  t("overview", "主机页：worker 停着（没有 GPU、曲线）、没有状态、连不上各有说明", () => {
    const S = ovCtx(OVS, RR);
    const old = page(S, "#/host/srv-old"); clean(old, "srv-old"); has(old, "数据还不够"); has(page(S, "#/host/srv-c"), "ssh: connect"); has(page(S, "#/host/srv-bad"), "status.json 解析不了");
    const bare = page(O, "#/host/没有的主机"); has(bare, "没有这台主机");
    has(run(O, 'hostPage("bare")'), "没有这台主机");
  });
  t("overview", "worker 进程在、这一轮慢（#599）：黄色「worker 慢」与黄点，不说容器重启、不说看板会拉起；进程不在的照旧红色「worker 不在」", () => {
    const S = ovCtx(OVS, RR), hs = run(S, "D.hosts"), slow = hs.find(h => h.id === "srv-slow");
    const al = run(S, `alertsOf(${JSON.stringify(slow)}).map(a => a.msg).join("\\n")`);
    has(al, "srv-slow：worker 在，但这一轮已 5 分钟没写完状态（看板不替换它"); ok(!al.includes("容器可能已重启") && !al.includes("看板会自动拉起"), al);
    const b = run(S, `hostStateBadge(${JSON.stringify(slow)})`); has(b, "b-warn"); has(b, ">worker 慢</span>"); ok(!b.includes(">准备中</span>"), b); has(b, "worker 慢（5 分钟未更新）"); has(b, "PID 4321");
    const stSlow = run(S, `hostState(${JSON.stringify(slow)})`);
    ok(stSlow.code === "prep" && stSlow.label === "worker 慢" && stSlow.detail === "5 分钟未更新", JSON.stringify(stSlow));
    ok(run(S, `hostState(${JSON.stringify({...slow, age: null})}).detail`) === "", "worker_slow 无 age 时 detail 应为空串");
    ok(run(S, `hostDot(${JSON.stringify(slow)})`) === "var(--warn)", "慢的该是黄点");
    const dead = {...slow, worker_alive: false, worker_slow: false};
    const bd = run(S, `hostStateBadge(${JSON.stringify(dead)})`); has(bd, "b-bad"); has(bd, ">掉线</span>"); has(bd, "worker 不在（5 分钟未更新）");
    has(run(S, `alertsOf(${JSON.stringify(dead)}).map(a => a.msg).join("\\n")`), "worker 不在，看板会自动拉起");
    ok(run(S, `hostDot(${JSON.stringify(dead)})`) === "var(--bad)", "进程不在的该是红点");
    const hp = page(S, "#/host/srv-slow"); clean(hp, "srv-slow"); has(hp, "worker 慢"); ok(!hp.includes("容器可能已重启"), "主机页不该说容器重启");
    ok(!hp.includes("worker 慢 · worker 慢"), "主机页不应重复出现 worker 慢");
    has(run(S, `wkDownWord(${JSON.stringify(slow)})`), "worker 慢"); has(run(S, `wkDownWord(${JSON.stringify(dead)})`), "worker 不在");
  });
  t("overview", "worker_slow 时管理员内网视角在总览/主机页/抽屉与菜单中均不显示「启动 worker」，进程不在时照常显示（#1746）", () => {
    const S = JSON.parse(JSON.stringify(OVS));
    const C = ovCtx(S, RR);
    run(C, 'ME = {name: "boss", role: "admin", role_name: "管理员", admin: true, ops: true, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project", "deploy", "admin"], own: [], hosts: []};');
    const slow = run(C, 'D.hosts.find(h => h.id === "srv-slow")');
    ok(slow && slow.worker_slow && !slow.worker_up, "快照中应含 worker_slow 主机 srv-slow");
    ok(!run(C, 'canStartWorker(D.hosts.find(h => h.id === "srv-slow"))'), "worker_slow 主机 canStartWorker 应为 false");
    ok(run(C, 'workerStartBtn(D.hosts.find(h => h.id === "srv-slow"))') === "", "worker_slow 主机 workerStartBtn 应为空");
    ok(run(C, 'workerStartMenuItem(D.hosts.find(h => h.id === "srv-slow"))') === null, "worker_slow 主机 workerStartMenuItem 应为 null");
    // 总览卡片墙、主机页与主机抽屉均不渲染「启动 worker」，且徽章为「worker 慢」、详情不重复
    const wall = run(C, 'hostCard(D.hosts.find(h => h.id === "srv-slow"), {mode: "wall"})');
    clean(wall, "worker_slow 总览卡片");
    has(wall, ">worker 慢</span>"); has(wall, "5 分钟未更新"); ok(!wall.includes("data-wstart=") && !wall.includes("启动 worker"), "总览卡片不应显示启动 worker");
    ok(!wall.includes("worker 慢 · worker 慢"), "总览卡片不应重复出现 worker 慢");
    const hp = page(C, "#/host/srv-slow");
    clean(hp, "worker_slow 主机页");
    has(hp, ">worker 慢</span>"); ok(!hp.includes('data-wstart="srv-slow"') && !hp.includes("启动 worker"), "主机页不应显示启动 worker");
    const drwHtml = run(C, 'hostDrawer("srv-slow")');
    clean(drwHtml, "worker_slow 主机抽屉");
    has(drwHtml, ">worker 慢</span>"); has(drwHtml, "5 分钟未更新"); ok(!drwHtml.includes('data-wstart="srv-slow"') && !drwHtml.includes("启动 worker"), "主机抽屉不应显示启动 worker");
    // 独立主机 worker_slow 时菜单与独立按钮同样不出现「启动 worker」
    run(C, '(() => { const h0 = D.hosts.find(h => h.id === "srv-slow"); h0.standalone = true; h0.owner = null; })()');
    ok(run(C, 'standaloneWkBtn(D.hosts.find(h => h.id === "srv-slow"))') === "", "独立主机 worker_slow 时 standaloneWkBtn 应为空");
    ok(run(C, 'standaloneWkMenuItems(D.hosts.find(h => h.id === "srv-slow")).length') === 0, "独立主机 worker_slow 时菜单应无启动 worker");
    // worker 进程确实不在（worker_alive: false, worker_slow: false）时照常显示「启动 worker」
    run(C, '(() => { const h0 = D.hosts.find(h => h.id === "srv-slow"); h0.standalone = false; h0.worker_alive = false; h0.worker_slow = false; })()');
    ok(run(C, 'canStartWorker(D.hosts.find(h => h.id === "srv-slow"))') === true, "worker_alive=false 且 worker_slow=false 时 canStartWorker 应为 true");
    has(run(C, 'workerStartBtn(D.hosts.find(h => h.id === "srv-slow"))'), 'data-wstart="srv-slow"');
    ok(!!run(C, 'workerStartMenuItem(D.hosts.find(h => h.id === "srv-slow"))'), "worker 不在时菜单应保留启动 worker");
    has(run(C, 'hostCard(D.hosts.find(h => h.id === "srv-slow"), {mode: "wall"})'), 'data-wstart="srv-slow"');
    has(page(C, "#/host/srv-slow"), 'data-wstart="srv-slow"');
  });
  t("overview", "在跑的占位任务写了 after=：预计结束与依据取项目看板（来自推演），详情不再写清单估时", () => {
    const j = {...OV.hosts[0].status.running[1], h: OV.hosts[0]};
    const e = run(O, `etaOf(${JSON.stringify(j)})`); ok(e.ts === NOW + H && e.src === "等 proj-a 的 alpha_train_s1、beta_eval_s7 跑完", JSON.stringify(e));
    const d = run(O, `jobDetail(${JSON.stringify(j)})`); has(d, "没有进度行，预计结束依据：等 proj-a 的 alpha_train_s1、beta_eval_s7 跑完"); ok(!d.includes("清单估时"), d);
  });
  t("overview", "任务详情的速度行：有进度行、还算不出速度写“暂无速度（进度 i/N）”，没有进度行才写“没有进度行”（#17）", () => {
    const det = i => run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[i], h: OV.hosts[0]})})`);
    const d = det(2); has(d, "暂无速度（进度 400/21050），预计结束依据：估时（进度刚开始）"); ok(!d.includes("没有进度行"), d);
    has(det(0), "2.5 步/分（预计结束依据：近期速度）");
  });
  t("overview", "etaOf：进度 → 推演的 run 条 → worker 的预计时长 → 清单估时 → 没有", () => {
    const r = run(O, `(() => { const [a, b] = D.hosts; const ja = {...a.status.running[0], h: a}, jb = {...b.status.running[0], h: b};
      const q = a.status.queues.find(q => q.root === ja.root && q.jobs === ja.queue), d = q.dur.alpha_train_s3;
      return [etaOf(ja), etaOf(jb), etaOf({...ja, prog: null, name: "x", est_min: 60}), etaOf({...ja, prog: null, name: "x", est_min: null}),
              etaOf({...ja, prog: null, name: "alpha_train_s3", est_min: 60}), d,
              etaOf({...ja, prog: null, name: "alpha_train_s3", est_min: 60, queue: "jobs/别的.txt"})]; })()`);
    ok(r[0].ts === NOW + 9 * H && r[0].src === "近期速度", JSON.stringify(r[0]));
    ok(r[1].ts === NOW + 2 * H && r[1].src === "worker 推演", JSON.stringify(r[1]));
    ok(r[2].ts === NOW - 2 * H + 3600 && r[2].src === "清单估时", JSON.stringify(r[2]));
    ok(r[3] === null);
    // #140：推演里没有这条 run 条时用 worker 给这条清单行的时长（同类历史等），不是原始 est_min；别的清单里的同名行不算
    ok(r[4].ts === NOW - 2 * H + r[5].min * 60 && r[4].src === r[5].src && r[5].min !== 60, JSON.stringify([r[4], r[5]]));
    ok(r[6].ts === NOW - 2 * H + 3600 && r[6].src === "清单估时", JSON.stringify(r[6]));
  });
  t("overview", "jobsTable / jobDetail / jobLine 的时刻与时长", () => {
    const r = run(O, `(() => { const a = D.hosts[0], j = {...a.status.running[0], h: a};
      return [jobsTable([j], true), jobsTable([{...j, t0: null}], true), jobDetail(j), jobLine(j), jobLine({...j, t0: null})]; })()`);
    has(r[0], `<td class="r" data-label="已跑">${run(O, `dur(${2 * H})`)}</td>`); has(r[0], `剩 ${run(O, `dur(${9 * H})`)} · ${run(O, `tsHM(${NOW + 9 * H})`)}`, "预计结束");
    has(r[1], `<td class="r" data-label="已跑">—</td>`, "没有 t0");
    has(r[2], `开始于 ${run(O, `ts(${NOW - 2 * H})`)}`);
    has(r[3], `已跑 ${run(O, `dur(${2 * H})`)}，预计 ${run(O, `tsHM(${NOW + 9 * H})`)}`); ok(!r[4].includes("已跑"), "没有 t0 还写已跑");
  });
  t("overview", "主机页：借来的主机写借用、归还约定与留量；自用主机写租期、本地依赖", () => {
    const b = page(O, "#/host/srv-b"); has(b, "OWNER"); has(b, "前不用：不给对方留余量"); has(b, "借用详情");   // 快照里 OWNER 说好不用（#30）
    const aw = run(O, "D.hosts[1].borrow.keep.away"); run(O, "delete D.hosts[1].borrow.keep.away");
    has(page(O, "#/host/srv-b"), "借来时对方空着，不预先留"); run(O, `D.hosts[1].borrow.keep.away = ${aw}`);
    const a = page(O, "#/host/srv-a"); has(a, "本地依赖"); has(a, run(O, "healText([{heal: true, how: 'copy', bytes: 3e9}])"));
    has(a, "1 格缺文件"); has(a, "alpha_need_w0");                     // 等待项的 miss 字段：概况条与本地依赖表都认它
    ok(run(O, "missW({status: {waiting: [{miss: true, why: \"x\"}, {why: \"缺本地文件：y\"}, {why: \"等资源\"}]}}).length") === 1, "missW：只认 miss 字段，不看文字");
    ok(run(O, "healText([{heal: true, how: 'copy', bytes: 3e9}])") === "从共享盘拷，约 30 秒");
    ok(run(O, "healText([{heal: true, how: 'copy', bytes: 60e9}])") === "从共享盘拷，约 10 分钟");
    ok(run(O, "healText([{heal: false}])") === "会失败");
  });
  t("overview", "主机压力与任务读写：主机页的限流、共享盘读写与基线、本地盘读写；任务详情与跑完的悬停", () => {
    const a = page(O, "#/host/srv-a"), ta = tips(a);
    has(a, "限流 38.5%"); has(a, "共享盘读写"); has(a, "31.4 ms/次"); has(a, "基线 20.0"); has(a, "本地盘读写"); has(a, "忙 38%");
    has(a, "background-color:var(--bad)", "比基线慢标红"); has(ta, "样本 120 / 288 个，还不够，先取 20 ms"); has(ta, "nvme0n1"); has(ta, "192.0.2.7");
    const b = page(O, "#/host/srv-b"), tb = tips(b);
    has(b, "此刻没有读写"); has(b, "基线 26.8"); has(tb, "3900 个样本"); has(tb, "PSI：近 60 秒有任务在等读写的时间占 2.1%");
    ok(!b.includes("本地盘读写"), "没找到本地盘的设备也画了一行"); ok(!b.includes("限流"), "没有限流计数也写了");
    const S = ovCtx(OVS, RR), old = page(S, "#/host/srv-old"); ok(!old.includes("共享盘读写") && !old.includes("本地盘读写"), "旧 worker 没有 press 也画了");
    const d = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[0], h: OV.hosts[0]})})`);
    has(d, "此刻 1.0 核、读 35.2 / 写 0.4 MiB/s"); has(d, "CPU 峰值 2.6 核"); has(d, "峰值 180.3 MiB/s"); has(d, "cpus=4 io=heavy");
    const h = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[1], h: OV.hosts[0]})})`); ok(!h.includes("CPU 与读写") && !h.includes("资源提示"), "旧 worker 的任务没有这些字段也写了");
    has(tips(run(O, "doneTable(D.hosts[0].done.map(r => ({...r, h: D.hosts[0]})), false)")), "读 48.0 GiB（峰值 210.5 MiB/s）、写 3.0 GiB（峰值 12.0 MiB/s）");
    ok(run(O, `ioText({cores_mean: 1})`) === "", "旧用量行没有这些字段也写了");
  });
  t("overview", "CPU 被配额限流（#39）：工作台告警指出超核的任务，主机表写 GPU 利用率与限流比例，资源卡标红并在条的悬停写超核", () => {
    const A = "srv-a（A6000）：容器 CPU 被配额限流 38.5%（已持续 25 分钟），超核的任务：Alpha 实验 的 alpha_train_s1 实测 9.2 核（给 4 核），线程数、进程数按 $LABMON_CPUS 设就不再抢核";
    ok(run(O, "allAlerts()").includes(A), "工作台告警没有限流那句：" + JSON.stringify(run(O, "allAlerts()")));
    ok(run(O, "alertsOf(D.hosts[0]).find(a => a.msg.includes('限流')).to") === "both");
    const home = page(O, "#/");
    has(home, 'class="hrow-gpu"'); has(home, 'class="bar xs hrow-bar"');
    has(tips(home), "（46%）"); has(tips(home), "近 10 分钟平均 88%"); has(tips(home), "近 10 分钟平均 0%");     // 近 10 分钟吃满程度（#51 + #404 + #665 + #789）
    has(home, 'style="color:var(--bad)"'); has(home, "限流 38.5%"); has(tips(home), "超核：Alpha 实验 的 alpha_train_s1 实测 9.2 核（给 4 核）");
    ok(!/限流 —|限流 null/.test(home), "没有限流计数的主机也写了");
    const a = page(O, "#/host/srv-a"); has(a, "限流 38.5%"); has(tips(a), "超核：给 4 核，1 分钟窗口实测 9.2 核"); has(tips(a), "持续限流 25 分钟");
    // 还没持续满：不告警、琥珀色；持续满但无超核且外部进程不足 1 核时不报告警，限流百分比与标红仍保留；外部进程 ≥ 1 核照常告警；缓过来（throttle 为 null）只剩灰色小字
    run(O, "D.hosts[0].status.throttle.alert = false");
    ok(!run(O, "allAlerts()").some(x => x.includes("限流")), "还没持续满也告警了"); has(page(O, "#/"), 'style="color:var(--warn)"');
    run(O, "D.hosts[0].status.throttle.alert = true; D.hosts[0].status.throttle.over = []; D.hosts[0].status.throttle.other = 0.3");
    ok(!run(O, "allAlerts()").some(x => x.includes("限流")), "无超核且无外部抢核仍报告警");
    ok(!run(O, "alertsOf(D.hosts[0])").some(a => a.msg.includes("限流")), "主机告警里仍有无动作价值的限流提示");
    const noOverHome = page(O, "#/"), noOverHost = page(O, "#/host/srv-a");
    has(noOverHome, 'style="color:var(--bad)"'); has(noOverHome, "限流 38.5%"); has(tips(noOverHome), "持续限流 25 分钟");
    has(noOverHost, 'style="color:var(--bad)"'); has(noOverHost, "限流 38.5%"); has(tips(noOverHost), "持续限流 25 分钟");
    run(O, "D.hosts[0].status.throttle.other = 3.24");
    ok(run(O, "allAlerts()").some(x => x.endsWith("labmon 之外的进程占 3.2 核")), "外部抢核 ≥1 核时未告警");
    ok(run(O, "thrText(D.hosts[0])").endsWith("labmon 之外的进程占 3.2 核"));
    run(O, "D.hosts[0].status.throttle = null");
    has(page(O, "#/"), '<span class="sm mut" style="" ');
    run(O, `D.hosts[0].status.throttle = ${JSON.stringify(OV.hosts[0].status.throttle)}`);
  });
  t("overview", "本地盘开机以来的新写入（#149）：主机页的资源行、概况条与「本地盘」选项卡，组内卡片的小标与抽屉，续租、关机、换人、批量续租的确认，借用归还的确认", () => {
    const LA = "本地盘开机以来 labmon 之外写了 11.7 GiB（/root/.cache/huggingface/hub、/root/work/ckpt、/opt/conda/pkgs），续租会清空，要留的先挪到共享盘";
    ok(run(O, "lwText(D.hosts[0].lw)") === LA, "lwText 与 fleet.lw_text 口径不同：" + run(O, "lwText(D.hosts[0].lw)"));   // 同一句在 test_fleet 里对 Python 也断言
    ok(run(O, 'lwPath("/root/.")') === "/root（本层）" && run(O, 'lwPath("/.")') === "/（本层）" && run(O, 'lwPath("/a/b")') === "/a/b");
    // 主机页：资源行的总量条（项目色的缓存、斜纹的 labmon 之外按目录）、过门槛的 --heat 数字与小标、概况条一句、原来的 /tmp 一行与「未纳管」没了
    O.RTAB = "lw"; const a = page(O, "#/host/srv-a"), ta = tips(a); O.RTAB = "done";
    has(a, "labmon 之外 <span class=\"heat-n hi\">11.4</span>"); has(a, "27.4 / 750 GiB"); has(a, '<span class="heat hi"'); has(a, "本地盘 11.7 GiB");
    has(ta, "/root/.cache/huggingface/hub\n4.8 GiB，最近写入 3.0 小时前"); has(ta, "proj-a 缓存 $LABMON_CACHE：14.0 GiB"); has(ta, LA + "\n各目录在下方「记录 · 本地盘」");
    ok(!a.includes("未纳管") && !a.includes("容器本地 /tmp"), "旧的 /tmp 一行还在");
    has(a, "开机以来新写的目录"); has(a, "/<wbr>root/<wbr>.cache/<wbr>huggingface/<wbr>hub"); has(a, "/root（本层）"); has(a, "其余 3 处"); has(a, "扫于 10 分钟前");
    // 选项卡里的总量条按写的总量画（缓存项目色、单格临时淡色、labmon 之外斜纹、/dev/shm）：各段加起来是整条；资源行的按配额画，只占一小截
    has(a, "proj-a 的缓存"); has(a, "斜纹：labmon 之外，按目录（过 1 GiB 变紫）");
    const wsum = js => [...run(O, js).matchAll(/width:([\d.]+)%/g)].reduce((s, m) => s + +m[1], 0);
    const whole = wsum("lwBar(D.hosts[0].lw, D.hosts[0].status.storage.local, true)"), cap = wsum("lwBar(D.hosts[0].lw, D.hosts[0].status.storage.local)");
    ok(Math.abs(whole - 100) < 1 && cap > 3 && cap < 4.5, `总量条各段之和：按写的 ${whole}%（该是 100%），按配额 ${cap}%（该是 27.4 / 750）`);
    // 借来的主机：目录从借来时算起；归还确认列借用期间 labmon 目录之外新写的（对方原有的不列）
    O.RTAB = "lw"; const b = page(O, "#/host/srv-b"); O.RTAB = "done";
    has(b, run(O, "ts(D.hosts[1].lw.scan.since)") + " 以后新写的目录"); has(b, "还有 1 个目录没扫"); has(b, "对方续租时清空");
    ok(!b.includes("续租会清空，要留的"), "借来的主机概况条不该提续租");
    for (const k of ["bret", "bnow"]) {
      const p = run(O, `POP = {k: "${k}", id: "srv-b"}; borrowBtns(srvById("srv-b"))`);
      has(p, "借用期间本地盘 labmon 目录之外新写了 1.6 GiB（多半是我们的任务写的：/root/beta_out、/tmp（本层））。归还只删 /tmp/labmon，这些留在 OWNER 那边、我们拿不到；要留的先挪到共享盘。", k);
    }
    ok(run(O, `lwLeft({lw: {scan: {b: 0.0001, top: []}}}, "x")`) === "" && run(O, "lwLeft(undefined, 'x')") === "", "不到 1 MiB 的不该说");
    // 组内：过门槛的卡片有小标，没过的没有；抽屉里一行总量条、一节明细（没扫的说为什么）
    const f = page(O, "#/hosts/scm"), card = id => { const i = f.indexOf(`id="fc-${id}"`), j = f.indexOf('id="fc-', i + 5); return f.slice(i, j < 0 ? undefined : j); };
    has(card("srv-d"), "本地盘 6.2 GiB"); ok(!card("srv-g").includes("本地盘"), "没过门槛的也标了");
    const d = page(O, "#/hosts/scm/srv/srv-d"); has(d, "<b>本地盘</b>"); has(d, "/<wbr>root/<wbr>data/<wbr>out/<wbr>run1"); has(d, "其余 5 处"); has(d, "扫于 30 分钟前");
    has(d, "labmon 之外 <span class=\"heat-n hi\">6.2</span>");
    has(page(O, "#/hosts/scm/srv/srv-b"), "借用中不扫：扫出来的混着我们的"); has(page(O, "#/hosts/scm/srv/srv-g"), "下一次探测时扫");
    has(page(O, "#/hosts/scm/srv/srv-a"), "/<wbr>root/<wbr>work/<wbr>ckpt", "自用主机的抽屉");
    // 确认：过门槛的要勾（同 fleetops._risk），勾选框说清是清空还是中断；续租一台、关机、换人、批量续租都一样
    ok(run(O, 'FRISKY(srvById("srv-d")) && !FBUSY(srvById("srv-d")) && !FRISKY(srvById("srv-g"))'), "FRISKY 没算上本地盘");
    const LD = v => `本地盘开机以来 labmon 之外写了 6.2 GiB（/root/data/out/run1、/root/.vscode-server、/home/u/.cache/pip），${v}会清空，要留的先挪到共享盘`;
    let r = run(O, 'POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))'); has(r, LD("续租")); has(r, "已和 PERSON3 说好，本地盘可以清空");
    r = run(O, 'goRenew(srvById("srv-d"))'); has(r, 'class="btn danger"'); has(r, "disabled>续租</button>", "没勾时确认钮该灰着、写「续租」不写「中断」");
    ok(run(O, 'renewAsk(srvById("srv-a"))').includes("确认可以中断、本地盘可以清空"), "自用主机在跑任务又写得多：两件都要说");
    // 分层（#14）：一句结论 → 琥珀框里要勾的 → 折起来的细节；细节的开合跟着 POP.more，重画不收回去
    r = run(O, 'POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))');
    has(r, '<div class="rk-say"><b>续租 PERSON3</b>：会清空本地盘上 labmon 之外写的 6.2 GiB。</div>'); has(r, '<div class="rk-need">');
    ok(r.indexOf("rk-need") < r.indexOf("<summary>细节</summary>"), "细节该在要勾的风险后面"); ok(!/<details class="rk-more" open>/.test(r), "细节缺省该收着");
    has(r.slice(r.indexOf("<summary>细节</summary>")), "停旧作业 → 提交新作业", "步骤该折进细节");
    ok(/<details class="rk-more" open>/.test(run(O, 'POP.more = true; renewAsk(srvById("srv-d"))')), "展开过的细节重画后又收起了");
    r = run(O, 'POP = {k: "renew", id: "srv-a", ack: false}; renewAsk(srvById("srv-a"))');
    has(r, "：会中断在跑的任务，清空本地盘上 labmon 之外写的"); has(r, "丢掉 1 格待跑任务要的本地文件。", "补不了的本地文件该进结论");
    ok(!run(O, 'renewAsk(srvById("srv-g"))').includes("rk-need"), "空闲又没写多少的不该有要勾的框");
    has(run(O, 'renewAsk(srvById("srv-g"))'), "现在没有实验在跑，本地盘也没写多少。"); run(O, "POP = null");
    r = run(O, 'POP = {k: "off", id: "srv-d", ack: false}; offAsk(srvById("srv-d"))'); has(r, LD("关机")); has(r, "本地盘可以清空"); ok(!r.includes("会中断它"), "只是本地盘写得多不该说中断");
    ok(run(O, 'offGo(srvById("srv-d"))').includes("disabled"), "没勾就能关机");
    r = run(O, 'FWIZ = {kind: "swap", sid: "srv-d", pv: {}, ack: false}; wizForm()'); has(r, LD("换人")); has(r, "已和 PERSON3 说好，本地盘可以清空"); run(O, "FWIZ = null");
    r = run(O, 'RPICK = {key: DH.renew(""), sel: new Set(["srv-d"]), ack: new Set()}; renewDrawer("")'); has(r, LD("续租")); has(r, 'data-rack="srv-d"'); has(r, "在跑实验或本地盘写得多：先勾选确认");
    ok(/data-fop="renewgo" disabled/.test(r), "没勾就能批量续租");
    ok(!/data-fop="renewgo" disabled/.test(run(O, 'RPICK.ack.add("srv-d"); renewDrawer("")')), "勾了确认还是不能批量续租");
    // 提交中勾选锁住：busy=true 时不允许再改勾选
    r = run(O, 'RPICK.busy = true; renewDrawer("")');
    ok(/data-rsel="srv-d" checked\s+disabled/.test(r) && /data-rack="srv-d" checked\s+disabled/.test(r), "提交中还能改勾选");
    run(O, "RPICK = null");
    // #316：借用中的在线服务器在抽屉、主机页与批量续租抽屉均允许直接续租（换人/换节点/关机/开保活仍隐藏）；批量续租默认不自动勾选借用机，单台入口默认勾选并走确认框
    const sbBtns = run(O, 'srvBtns(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(sbBtns, 'data-fop="renewone"');
    ok(!sbBtns.includes('data-kind="swap"') && !sbBtns.includes('data-kind="move"') && !sbBtns.includes('data-fop="offpick"') && !sbBtns.includes('data-fop="ka"'),
      "借用中服务器抽屉仍应隐藏换人、换节点、关机、开保活");
    ok(!run(O, 'srvBtns({...D.fleet.servers.find(s => s.id === "srv-b"), state: "down"})').includes('data-fop="renewone"'),
      "掉线的借用机不该显示续租按钮");
    has(run(O, 'hostCard(D.hosts.find(h => h.id === "srv-b"), {mode: "page"})'), 'data-fop="renewone"', "主机页借用机统一主机卡应同步开放续租按钮");
    r = run(O, 'RPICK = null; renewDrawer("")');
    ok(!/data-rsel="srv-b"[^>]*checked/.test(r), "批量续租抽屉打开时默认不应自动勾选借用中服务器");
    ok(!/data-rsel="srv-b"[^>]*disabled/.test(r), "借用中的服务器在批量续租里应允许手动勾选");
    has(r, "正借来在用：续租会重启容器并重新拉起借用 worker");
    r = run(O, 'RPICK = null; renewDrawer("srv-b")');
    ok(/data-rsel="srv-b" checked/.test(r), "从单台入口打开批量续租抽屉时应默认勾选借用中服务器");
    ok(JSON.stringify(run(O, "rpBody(RPICK).ids")) === '["srv-b"]', "rpBody 应包含已勾选的借用中服务器");
    has(r, 'data-rack="srv-b"', "在跑任务的借用中服务器应照常要求勾选确认");
    ok(/data-fop="renewgo" disabled/.test(r), "未勾选确认时不应允许提交续租");
    ok(!/data-fop="renewgo" disabled/.test(run(O, 'RPICK.ack.add("srv-b"); renewDrawer("srv-b")')), "勾选确认后应允许提交续租");
    // #316 审查回归：借用机纯 CPU 任务（sample.work 只有保活、顶层 work 有 cpu_job）仍触发 FRISKY 并写出任务名；不可自愈本地依赖不写“续租完先不恢复放行”
    r = run(O, `POP = {k: "renew", id: "srv-b", ack: false}; renewAsk({...srvById("srv-b"), state: "job", work: [{kind: "job", label: "cpu_job"}], sample: {work: [{kind: "keepalive", label: "保活"}]}})`);
    has(r, "在跑任务（cpu_job），续租会中断它");
    has(r, 'class="rk-need"');
    r = run(O, `(() => { const h = D.hosts.find(e => e.id === "srv-b"), orig = h.status.local; h.status.local = {jobs: [{job: "dep_job", heal: false, files: ["/tmp/x/a.bin"], bytes: 1024}]}; try { POP = {k: "renew", id: "srv-b", ack: false}; return renewAsk(srvById("srv-b")); } finally { h.status.local = orig; POP = null; } })()`);
    has(r, "续租完会直接拉起借用 worker 放行");
    ok(!r.includes("续租完先不恢复放行"), "借用机不走 held 态，不应提示续租完先不恢复放行");
    run(O, "RPICK = null");
    const bsDown = run(O, 'borrowSec({...D.fleet.servers.find(s => s.id === "srv-b"), state: "down"})');
    has(bsDown, "这台已掉线，ssh 连不上时无法直接归还或续租：若怀疑作业已被平台停掉，先在平台服务器页点「与平台核对」");
    ok(!run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))').includes("这台已掉线"), "在线的借用机不该出掉线解开提示");
    // 预备续租的确认也提一句
    has(run(O, 'POP = {k: "reserve", id: "srv-a"}; renewBtns(D.hosts[0])'), LA); run(O, "POP = null");
  });
  t("overview", "CPU 记账、页缓存、让路与读写拥塞嫌疑：主机页的 CPU 与内存两行、任务详情与等待表的估计、CPU 被挡的告警、记录页的分类", () => {
    const a = page(O, "#/host/srv-a"), ta = tips(a);
    has(a, "记账 4.0 / 17"); has(a, "可放 12.5"); has(ta, "放行按 CPU 记账"); has(ta, "alpha_train_s1：记账还没占上的 3.0 核"); has(ta, "$LABMON_CPUS 是开跑时给它记的核数");
    has(a, "收不回 4.5"); has(ta, "页缓存 15.4 GiB"); has(ta, "放行与内存闸门不算它"); has(ta, "红线 90% 暂停放行，降至 85% 恢复");
    has(ta, "共享盘扫描与拷本地依赖先让路"); has(ta, "此刻：慢"); has(ta, "先不开始新的扫描，同一件最多推迟 30 分钟");
    const b = page(O, "#/host/srv-b"); has(b, "记账 1.2 / 7"); has(b, "可放 4.8"); ok(!tips(b).includes("此刻：慢"), "共享盘不慢也写了慢");
    const S = ovCtx(OVS, RR), old = page(S, "#/host/srv-old"); ok(!old.includes("记账 ") && !old.includes("可放 "), "旧 worker 没有 room 也画了记账、可放");
    const d = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[0], h: OV.hosts[0]})})`);
    has(d, "CPU 4.0 核（内存、显存 = max(估计值, 实测)"); has(d, "CPU 4 核（提示值）"); has(d, "cpus= 计核数，scratch= 计暂存空间（GiB），io= 只记录");
    // #582：用卡的进程退出、同类不回卡的显存让出：记账一行写“显存已让出（GPU 段几点结束）”，没让出的不写
    const r0 = OV.hosts[0].status.running[0], dv = run(O, `jobDetail(${JSON.stringify({...r0, vrel: r0.t0 + 600, acct: {...r0.acct, vram: 0}, h: OV.hosts[0]})})`);
    has(dv, "显存 0.0 GiB"); has(dv, "，显存已让出（GPU 段 "); has(dv, "显存按实测让出"); ok(!d.includes("显存已让出"), "没让出的也写了显存已让出");
    // #873：在跑手写 ram= 保守收缩在任务详情「记账」行展示原提示与实测峰值，且恶意字符串零未转义标签
    const drs = run(O, `jobDetail(${JSON.stringify({...r0, acct: {...r0.acct, ram: 6.0}, ram_shrunk: {from: 24.0, to: 6.0, peak: 2.0}, h: OV.hosts[0]})})`);
    has(drs, "内存 6.0 GiB（已按实测峰值 2.0 GiB 收缩，原提示 24.0 GiB）"); has(drs, "手写 ram= 稳定运行满 30 分钟且物理水位充裕时按实测峰值保守收缩");
    ok(!d.includes("已按实测峰值"), "未收缩任务不应显示已按实测峰值收缩");
    const drsBad = run(O, `jobDetail(${JSON.stringify({...r0, acct: {...r0.acct, ram: 6.0}, ram_shrunk: {from: BAD, to: 6.0, peak: BAD}, h: OV.hosts[0]})})`);
    clean(drsBad, "ram_shrunk XSS 转义");
    // 次要建议 2 回归：peak / from 为 null 或空串不得经一元 + 强转成 0.0 GiB 误渲染
    for (const badSh of [{from: null, to: 6.0, peak: null}, {from: "", to: 6.0, peak: ""}, {from: 24.0, to: 6.0, peak: null}]) {
      const drsNull = run(O, `jobDetail(${JSON.stringify({...r0, acct: {...r0.acct, ram: 6.0}, ram_shrunk: badSh, h: OV.hosts[0]})})`);
      ok(!drsNull.includes("已按实测峰值"), "非数字 ram_shrunk 不应渲染收缩说明：" + JSON.stringify(badSh));
    }
    const w = run(O, "waitingTable(D.hosts[0].status.waiting.map(x => ({...x, h: D.hosts[0]})), false)");
    has(tips(w), "CPU 8 核（同名 近 3 次峰值 ×1.1）"); has(w, "CPU 不够：要 8 核");
    // #61：内存（ram_src）与显存（src）的估计来源不同时分开写，相同时只写一次
    has(tips(w), "内存 5.8 GiB（同队列 近 2 次峰值 ×1.1）、每卡显存 20.9 GiB（提示值）"); has(d, "估计 内存 5.8 GiB、每卡显存 20.9 GiB（同 tag 近 5 次峰值 ×1.1）");
    const rb = OV.hosts.flatMap(h => (h.status?.running || []).map(j => ({...j, h}))).find(j => j.name === "beta_eval_s7");
    has(run(O, `jobDetail(${JSON.stringify(rb)})`), "估计 内存 3.0 GiB、每卡显存 7.0 GiB（提示值）");
    ok(run(O, 'estText({ram: 3, vram: 7, src: "提示值"})') === "内存 3.0 GiB（）、每卡显存 7.0 GiB（提示值）", "缺 ram_src 不应再回退读 src");
    const al = run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n"); has(al, `beta_eval_s1 因 CPU 被挡 ${run(O, "dur(900)")}：CPU 不够`);
    ok(!al.includes("alpha_train_s2 因 CPU"), "没被 CPU 挡的也报了");
    ok(JSON.stringify(run(O, 'evk("io_suspect")')) === JSON.stringify(["读写拥塞嫌疑", "warn", "disk"]), "io_suspect 的名字与分类");
    has(run(O, "recList(RR)"), "读写拥塞嫌疑：alpha_train_s1");
  });
  t("overview", "告警给谁看（#142）：依赖等不来、因 CPU 被挡只给实验会话，不算总览、侧栏与主机圆点，主机页折在「给实验会话的提示」里", () => {
    const to = run(O, "alertsOf(D.hosts[0]).map(a => [a.to, a.msg])"), ag = to.filter(([w]) => w === "agent").map(([, m]) => m);
    ok(ag.some(m => m.includes("beta_eval_s3 等的 beta_prep 跑失败了")) && ag.some(m => m.includes("因 CPU 被挡")), "依赖、CPU 该只给会话：" + JSON.stringify(to));
    ok(to.every(([w]) => ["user", "agent", "both"].includes(w)), "受众写错：" + JSON.stringify(to));
    const all = run(O, "allAlerts()").join("\n"); ok(!all.includes("因 CPU 被挡") && !all.includes("等的 beta_prep 跑失败了"), "总览算进了只给会话的：" + all);
    const nb = run(O, `navModel(route()).top.find(x => x.k === "hosts").bad`); ok(nb === run(O, "homeKpiAlertData(false).al.length + homeKpiAlertData(false).fal.length"), "侧栏红点算进了只给会话的：" + nb);
    const hp = page(O, "#/host/srv-a"), box = hp.slice(hp.indexOf('<div class="alerts">'), hp.indexOf("</div></div>", hp.indexOf('<div class="alerts">')));
    ok(!box.includes("因 CPU 被挡"), "主机页红框里有只给会话的");
    const fold = hp.slice(hp.indexOf('<details class="agal'), hp.indexOf("</details>", hp.indexOf('<details class="agal')));
    has(fold, `给实验会话的提示 ${ag.length} 条`); has(fold, "因 CPU 被挡"); ok(!/<details class="agal[^>]*\bopen\b/.test(fold), "主机页的提示该默认折叠");
    // 借来的约定挡住两边都要：工作台上写给用户的那句（borrow.late_say），不写给会话的命令
    const bc = run(O, "alertsOf(D.hosts[1])").find(a => a.msg.includes("不会在这台放行")); ok(bc.to === "both" && !bc.msg.includes("labmon worker add"), JSON.stringify(bc));
  });
  t("overview", "alertsOf：可续租时有 [fleet] 段说到主机页点，没有就说去平台；掉线、旧状态、租期将到", () => {
    const a = run(O, `alertsOf({...D.hosts[0], renew: {state: "ready", why: "都跑完了"}}).map(a => a.msg)`).join("\n"); has(a, "到主机页点「续租」");
    const S = ovCtx(OVS, RR), s = run(S, "D.hosts.map(h => alertsOf(h).map(a => a.msg))");
    has(s[0].join("\n"), `掉线 ${run(S, "dur(20 * 60)")}。租期已到`); has(s[1].join("\n"), "请到平台手动续租"); has(s[1].join("\n"), `worker 已 ${run(S, "dur(1000)")}没更新状态`);
    ok(!s.flat().join("\n").includes("labmon worker start"), "告警不应再暴露 labmon worker start 命令");
    has(s[3].join("\n"), "读不出"); ok(!leak(s.flat().join("\n")), "告警里漏 NaN/undefined");
    has(run(O, `alertsOf({...D.hosts[0], lease_end: D.generated + 3600}).map(a => a.msg)`).join("\n"), "到期");
    const dw = run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n"); ok(dw.includes("的 beta_eval_s3 等的 beta_prep 跑失败了"), "依赖等不来：" + dw);
    ok(!run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n").includes("beta_eval_s2"), "被临时指令挡住的不报警");
    const bc = run(O, "alertsOf(D.hosts[1]).map(a => a.msg)").join("\n");                 // 借来的主机上约定归还挡住、不会再放的清单（borrow.late_jobs）
    has(bc, "srv-b：Beta 实验 的 车道 3 · b3 还有 2 个任务不会在这台放行：约定归还 11-14 09:00 前跑不完（估 330 分钟）；截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它，由实验会话换到别的在用主机");
    ok(!bc.includes("改约定"), "截止取对方租期时不写改约定");                 // 车道名取 laneOf + laneName，文字取 borrow.late_say
    has(run(O, `alertsOf({...D.hosts[1], borrow: {...D.hosts[1].borrow, late: [{...D.hosts[1].borrow.late[0], queue: "jobs/zz.txt"}]}}).map(a => a.msg)`).join("\n"), "的 jobs/zz.txt 还有", "对不上快照车道的用队列名");
    ok(!run(O, "alertsOf({...D.hosts[1], borrow: {...D.hosts[1].borrow, late: []}}).map(a => a.msg)").join("\n").includes("不会在这台放行"), "没有 late 也报了约定挡住");
    has(page(O, "#/host/srv-b"), "不会在这台放行");
  });
  t("overview", "主机页卡片操作：主机在 [fleet] 里才给「续租」按钮，不在就只有预备 / 取消预备", () => {
    const h = run(O, 'hostCard(D.hosts[0], {mode: "page"})'); has(h, "renewone"); has(h, "预备续租"); has(h, "本地依赖 2 格");
    const S = ovCtx(OVS, RR), h2 = run(S, 'hostCard(D.hosts[1], {mode: "page"})'); ok(!h2.includes("renewone"), "主机清单没有 [fleet] 段还给了续租一台的按钮"); has(h2, "取消预备");
    clean(run(O, 'hostCard(D.hosts[1], {mode: "page"})'), "借来的主机页卡片");
    const bs = run(O, "borrowSec(D.fleet.servers[0])"); has(bs, `借来</span><span>${run(O, `ts(${NOW - 16 * H})`)}`, "借用抽屉：借来的时刻是 epoch 秒，经 ts");
    ok(run(O, "dtLocal(0)") === "" && /^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(run(O, `dtLocal(${NOW})`)), "dtLocal：epoch 秒 → 时刻控件的值");
  });
  t("overview", "窄屏的弹窗贴在屏幕底部，宽表照常横向滚，页面不被撑宽（Issue #11）", () => {
    const m = /@media \(max-width: 860px\) \{([\s\S]*?)\r?\n\}\r?\n<\/style>/.exec(ovHtml); ok(m, "找不到窄屏一段");
    const nar = m[1].replace(/\s+/g, " ");                 // 空白压成一个空格再比，换行、对齐改了不误报
    ok(/\.scroll:has\(\.pop\) ?\{ ?overflow-x: auto;? ?\}/.test(nar), "窄屏下开着弹窗的滚动区又不滚了（宽表会把整页撑宽）");
    ok(/\.pop, ?\.pop-l \.pop ?\{ ?position: fixed; top: auto;[^}]*bottom: calc\(var\(--tabh\) \+ var\(--kb, 0px\)\);[^}]*max-width: none;[^}]*overflow-y: auto;/.test(nar),
       "窄屏的弹窗要 fixed 贴底、让出底栏与软键盘、太高时自己滚");
    ok(/:focus\) \.pop, ?#drw \.pop ?\{ ?bottom: calc\(8px \+ env\(safe-area-inset-bottom\) \+ var\(--kb, 0px\)\);/.test(nar), "打字时（底栏收起）与抽屉里的弹窗贴到底、让出软键盘");
    ok(/body:has\(#drw [^{]*:focus\) #drw \.pane ?\{ ?bottom: var\(--kb, 0px\);/.test(nar), "抽屉里打字时抽屉要让出软键盘（批量续租底部的验证码，Codex 审查 #20）");
    ok(/\.scroll:has\(\.pop\) ?\{ ?overflow: visible;? ?\}/.test(ovHtml.slice(0, m.index).replace(/\s+/g, " ")), "宽屏的弹窗不被滚动区裁掉（这条不能丢）");
    // fitPops：量软键盘占掉的高度与看得见的高度；贴底（fixed）的不挪；宽屏的超出所在区域（与视口取交）左边往右挪、右边往左挪（#143：抽屉里靠右、向右开的弹窗）
    const O = ovCtx(OV, RR);
    run(O, `SP = {}; document.documentElement.style.setProperty = (k, v) => { SP[k] = v; };
      DB = {getBoundingClientRect: () => ({left: 600, right: 1200})};      // 抽屉贴右，比视口（1000 宽）还宽出一截
      mkPop = (pos, left, right, db) => ({pos, style: {}, offsetLeft: 10, closest: q => q === ".db" && db ? DB : null, getBoundingClientRect: () => ({left, right})});
      PS = [mkPop("fixed", -40, 200), mkPop("absolute", -40, 200), mkPop("absolute", 900, 1180, true), mkPop("absolute", 650, 900, true)];
      PS[0].style.right = "-57px"; PS[0].style.left = "3px"; document.querySelectorAll = q => q === ".pop" ? PS : [];
      getComputedStyle = el => ({position: el.pos}); visualViewport = {height: 500, offsetTop: 20}; innerHeight = 800; document.documentElement.clientWidth = 1000; fitPops()`);
    ok(run(O, 'SP["--kb"]') === "280px" && run(O, 'SP["--vvh"]') === "500px", "软键盘：" + JSON.stringify(run(O, "SP")));
    const ps = i => run(O, `PS[${i}].style.left + "|" + PS[${i}].style.right`);
    ok(ps(2) === "-178px|auto", "抽屉里超出视口右边的弹窗没往左挪回视口（#143）：" + ps(2));
    ok(run(O, `(() => { const f0 = fitPops; let n = 0; fitPops = () => n++; location.hash = "#/p/proj-a/manage"; render(true); render(false); fitPops = f0; location.hash = "#/"; return n; })()`) === 2,
       "项目页（「管理」抽屉）重画后没量弹窗（#143）");
    ok(ps(0) === "|", "宽屏挪过又转到窄屏的弹窗，内联的 left、right 没清掉（会盖过贴底的样式、伸出屏幕）：" + ps(0));
    ok(ps(1) === "58px|auto", "宽屏超出左边的没往右挪到区域左边 8px 处：" + ps(1));
    ok(ps(3) === "|", "放得下的弹窗不该挪：" + ps(3));
    run(O, "SP = {}; visualViewport = undefined; fitPops()"); ok(!("--kb" in run(O, "SP")), "没有 visualViewport 时不该写 --kb");
  });
  t("overview", "选一个将来的时刻（Issue #9、#26）：whenPick 的日期框 + 时分下拉、缺省现在、小签累加、一句到几点；过去的、没填完的、停在现在的拦下；显示经 tsNear", () => {
    const O = ovCtx(OV, RR), T = NOW + 26 * H + 37 * 60, until = OV.fleet.servers.find(s => s.id === "srv-b").borrow.until;
    ok(new Date(until * 1000).getMinutes() === 37, "快照里的约定该是 18:37");
    // 借用抽屉、概况条、小标签：约定与截止经 tsNear（今天的只写时分），精确到分
    const bs = run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(bs, `约定</span><span>${run(O, `tsNear(${until})`)}</span>`, "借用抽屉的约定"); has(bs, `截止</span><span>${run(O, `tsNear(${NOW + 6 * 86400})`)} `, "借用抽屉的截止");
    ok(run(O, `tsNear(${until})`).endsWith(":37"), "约定要写到分");
    const soon = NOW + 120, near = run(O, `tsNear(${soon})`), bb = run(O, `hostTags({...D.hosts[1], borrow: {...D.hosts[1].borrow, cutoff: ${soon}, why: "约定"}, tags: undefined}, {now: D.generated})`);
    has(bb, "借自 OWNER"); has(bb, `${near} 前跑得完的任务才放行（约定）`); clean(bb, "约定在今天的借用标签");
    if (new Date(soon * 1000).toDateString() === new Date().toDateString()) ok(near === run(O, `tsHM(${soon})`), "今天的只写时分：" + near);
    has(run(O, `borrowText({...D.hosts[1].borrow, cutoff: ${soon}, why: "约定"}, D.generated)`), `${near} 前跑得完的任务才放行（约定）`);
    // 借来用的表单（Issue #26）：日期框 + 时、分两个下拉（分按 5 分钟一档，已有的值不在档上时另加它那一分），小签、一句到几点
    const form = v => run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: ${v}, ok: true, light: true, ack: false}; borrowForm(srvById("srv-d"))`);
    const TD = run(O, `dtLocal(${T})`), [, TDd, TDh, TDm] = /^(.*)T(\d\d):(\d\d)$/.exec(TD);
    let f = form(`dtLocal(${T})`);
    has(f, `<input type="date" id="fbuntil" class="when-in when-d" min="${run(O, "dtLocal(Date.now() / 1000).slice(0, 10)")}" value="${TDd}">`);
    ok(!/type="datetime-local"/.test(f), "还在用 datetime-local（有的浏览器只弹日期，时分要手打）");
    ok(new RegExp(`id="fbuntil-h"[^>]*>(<option>\\d\\d</option>)*<option selected>${TDh}</option>`).test(f), "时的下拉没选中 " + TDh);
    ok(new RegExp(`id="fbuntil-m"[^>]*>.*<option selected>${TDm}</option>`).test(f), "分的下拉没选中 " + TDm + "（不在 5 分钟档上的要另加）");
    ok((f.match(/<select id="fbuntil-m"[^]*?<\/select>/)[0].match(/<option/g) || []).length === 12 + (+TDm % 5 ? 1 : 0), "分的下拉按 5 分钟一档");
    ok(!/<option value="" selected>--/.test(f), "有值时不该留「--」");
    for (const c of [">现在<", ">+1 小时<", ">+3 小时<", ">+1 天<", ">+3 天<", ">不约定<"]) has(f, c, "小签");
    for (const c of ["+2 小时", "明早 9 点", "今晚 23 点"]) ok(!f.includes(c), "旧的快捷小签没删：" + c);
    has(f, `到 <b>${run(O, `tsNear(${T})`)}</b>，还有 `); has(f, "约定还的时间"); clean(f, "借来用的表单");
    // 不约定：空着时两个下拉写「--」、「不约定」选中；点「借来用」照样发（until 为空）
    f = form('""'); has(f, "不约定：只按对方租期截止"); has(f, `class="wq clr on"`, "空着时「不约定」选中"); ok((f.match(/<option value="" selected>--<\/option>/g) || []).length === 2, "空着时时、分写「--」");
    run(O, `FP = []; fleetPost = async (k, b) => { FP.push(b); return {}; }; pollOps = () => {}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 1 && run(O, "FP[0].until") === null, "不约定没发出去：" + JSON.stringify(run(O, "FP")));
    // 缺省：打开借来用的弹窗，值是现在的下一个 5 分钟档；说明行写“请选一个将来的时刻”（不标红），点确认时拦下
    run(O, `POP = null; borrowAct("bpick", "srv-d")`);
    const wn = run(O, "whenNow()"), now = Date.now() / 1000;
    ok(wn % 300 === 0 && wn >= now - 1 && wn - now <= 300, "whenNow 该是下一个 5 分钟档：" + (wn - now));
    ok(run(O, "POP.until") === run(O, `dtLocal(${wn})`) && run(O, "POP.wnow") === true, "缺省该是现在：" + run(O, "POP.until"));
    f = run(O, 'borrowForm(srvById("srv-d"))');
    has(f, `<span class="mut">请选一个将来的时刻`); ok(!f.includes(`class="when bad"`), "缺省（现在）不该一打开就标红"); ok(/class="wq on"[^>]*>现在</.test(f), "缺省时「现在」选中");
    run(O, `FP = []; POP.ok = true; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 0, "停在「现在」还发了请求"); ok(!run(O, "POP.err"), "拦下时又写了一行红字");
    has(run(O, 'whenSay(POP.until, "不约定", {fresh: true, stop: true})'), `<span class="bad">请选一个将来的时刻`, "拦下后说明行标红");
    // 小签在当前的值上累加（可连点）；「现在」回到下一个 5 分钟档；清空是不约定
    run(O, `whenTap({add: "24"}); whenTap({add: "24"})`);
    ok(run(O, "POP.until") === run(O, `dtLocal(${wn + 48 * H})`) && run(O, "POP.wnow") === false, "点两次 +1 天该是 +2 天：" + run(O, "POP.until"));
    run(O, `whenTap({add: "3"})`); ok(run(O, "POP.until") === run(O, `dtLocal(${wn + 51 * H})`), "+3 小时接着加");
    has(run(O, 'borrowForm(srvById("srv-d"))'), `到 <b>${run(O, `tsNear(${wn + 51 * H})`)}</b>`);
    run(O, `FP = []; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 1 && run(O, "FP[0].until") === wn + 51 * H, "累加后的约定没发对：" + JSON.stringify(run(O, "FP")));
    run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${T}), ok: true, light: true}; whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(${T + H})`), "+1 小时要加在选择器当前的值上");
    run(O, `whenTap({wq: "now"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow())`) && run(O, "POP.wnow") === true, "「现在」没回到现在");
    run(O, `whenTap({wq: "clr"})`); ok(run(O, "POP.until") === "" && run(O, "POP.wnow") === false, "清空没变成不约定");
    run(O, `whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${H})`), "空着时 + 从现在加");
    // 已经过去的值（改约定时原约定已过）：+ 从现在加，不在过去的值上加
    run(O, `POP.until = dtLocal(${NOW - 5 * H}); whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${H})`), "过去的值点 + 该从现在加：" + run(O, "POP.until"));
    run(O, `POP.until = "T15:25"; whenTap({add: "24"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${24 * H})`), "没填完的点 + 该从现在加");
    // 焦点停在时刻控件上点小签：先失焦再重画（common.js 的点击处理），显示的与 POP 里的（也就是要发的）一致；不失焦时 render(false) 被 editing 挡住（审查 #27 第 1 条，#131）
    {
      const Q = ovCtx(OV, RR, "#/"), F = NOW + 26 * H, D9 = run(Q, `dtLocal(${F})`).slice(0, 10) + "T09:55";
      run(Q, `render(true); POP = {k: "sf", id: "proj-b", until: "${D9}", wnow: false}; render(true); BL = 0`);
      has(el(Q, "view").innerHTML, `<option selected>09</option>`, "改时 09 后的弹窗");
      for (const k of [{when: "schu", add: "3"}, {when: "schu", wq: "now"}, {when: "schu", wq: "clr"}]) {
        run(Q, `document.activeElement = {type: "select-one", closest(q) { return /select/.test(q) ? this : null; }, blur() { BL++; document.activeElement = document.body; }}`);
        clickOn(Q, "[data-when]", k, "button");
        ok(run(Q, "document.activeElement === document.body"), JSON.stringify(k) + "：点小签前没让时刻控件失焦");
        if (k.add) has(el(Q, "view").innerHTML, `<option selected>12</option>`, "点 +3 小时后重画没跟上（发的是 12:55、显示还是 09:55）");
        if (k.wq === "now") has(el(Q, "view").innerHTML, `<option selected>${run(Q, "dtLocal(whenNow()).slice(11, 13)")}</option>`, "点「现在」后重画没跟上");
        if (k.wq === "clr") has(el(Q, "view").innerHTML, `class="wq clr on"`, "点「无期限」后重画没跟上");
      }
      ok(run(Q, "BL") === 3, "失焦次数：" + run(Q, "BL"));
    }
    // 改约定：已有的约定照旧；没约定的借用缺省仍是不约定
    run(O, `POP = null; borrowAct("bedit", "srv-b")`); ok(run(O, "POP.until") === run(O, `dtLocal(${until})`) && !run(O, "POP.wnow"), "改约定的缺省该是现在的约定");
    // 改了日期、时或分：空着的另外几段从现在补上；日期只填一半（badInput）算没填完
    const nextDay = run(O, "dtLocal(whenNow() + 86400).slice(0, 10)");
    run(O, `WB = (() => { const ps = [{value: "${nextDay}", validity: {}}, {value: ""}, {value: ""}], say = {dataset: {none: "不约定", empty: "不约定"}, innerHTML: ""};
      const box = {querySelectorAll: q => q === ".when-in" ? ps : [], querySelector: () => say, classList: {toggle(c, on) { box.bad = on; }}};
      ps.forEach(p => { p.closest = () => box; }); return {ps, say, box}; })(); POP = {k: "bor", id: "srv-d", until: "", wnow: true}; whenInput(WB.ps[0])`);
    ok(run(O, "POP.until") === `${nextDay}T` + run(O, "dtLocal(whenNow()).slice(11)") && run(O, "POP.wnow") === false, "选了日期没补时分：" + run(O, "POP.until"));
    has(run(O, "WB.say.innerHTML"), "到 <b>"); ok(!run(O, "WB.box.bad"), "补齐的不该标红");
    run(O, `WB.ps[0].value = ""; WB.ps[0].validity = {badInput: true}; whenInput(WB.ps[0])`);
    ok(run(O, "whenHalf(POP.until)"), "日期只填一半该算没填完：" + run(O, "POP.until")); has(run(O, "WB.say.innerHTML"), "没填完"); ok(run(O, "WB.box.bad"), "没填完的要标红");
    // 过去的：标红并拦下
    f = form(`dtLocal(${NOW - 600})`); has(f, `<span class="bad">${run(O, `tsNear(${NOW - 600})`)} 已经过去了`); clean(f, "过去的约定");
    has(f, `class="when bad"`, "过去的时刻：控件标红");
    // 点「借来用」时约定已过去：不发请求，也不另写一行红字（说明行就是提示）
    run(O, `FP = []; POP.ok = true; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 0, "过去的约定还发了请求"); ok(!run(O, "POP.err"), "拦下时又写了一行红字：" + run(O, "POP.err"));
    ok(!run(O, 'borrowForm(srvById("srv-d"))').includes("rn-err"), "拦下后表单里多出 rn-err");
    // 没填完（缺日期，或日期框 badInput）：拦下，不当成「不约定」
    run(O, `FP = []; POP.until = "T15:25"; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 0, "缺日期的约定发了出去");
    run(O, `FP = []; POP.until = ""; document.getElementById("fbuntil").validity = {badInput: true}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 0, "没填完的约定被当成不约定发了出去"); run(O, `document.getElementById("fbuntil").validity = {badInput: false}`);
    ok(run(O, 'whenSay("T15:25", "不约定：只按对方租期截止", {empty: "不约定"})').includes("没填完"), "没填完的说明");
    // 约定晚于对方租期截止：说明行写按租期截止
    const cut = OV.fleet.servers.find(s => s.id === "srv-b").lease_cut;
    f = run(O, `POP = {k: "bor", id: "srv-b", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, ack: false}; borrowForm(srvById("srv-b"))`);
    has(f, `晚于 ${run(O, `tsNear(${cut})`)}（租期截止），按它截止`, "约定晚于租期截止");
    f = run(O, `POP.until = dtLocal(${cut - 3600}); borrowForm(srvById("srv-b"))`); ok(!f.includes("按它截止"), "早于租期截止的不该提");
    // 对方说好不用（#30）：勾选框要有约定时间，勾上的随请求发 away；说明句、抽屉的标签都换成说好不用
    f = run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: "", ok: true, light: true, away: true}; borrowForm(srvById("srv-d"))`);
    ok(/data-baway\s+disabled/.test(f), "不约定时说好不用该灰掉"); has(f, "说好不用要有个时限：先选约定时间");
    f = run(O, `POP.until = dtLocal(${until}); borrowForm(srvById("srv-d"))`); ok(/data-baway checked\s*>/.test(f), "有约定时说好不用该能勾"); has(f, "说好约定时间前不用：不给这人留余量");
    run(O, `FP = []; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 1 && run(O, "FP[0].away") === true, "说好不用没发出去：" + JSON.stringify(run(O, "FP")));
    run(O, `FP = []; POP = {k: "bor", id: "srv-d", sel: new Set(), until: "", ok: true, light: true, away: true}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 1 && run(O, "FP[0].away") === false, "不约定时不该发 away");
    // 说明句：勾了说好不用就不再接“按近 7 天推荐、超出的部分不放”；勾选框与约定时间改了，说明句就地跟上（焦点在控件上时 render(false) 被跳过）
    f = run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, away: true}; borrowSay(srvById("srv-d"), POP)`);
    has(f, "前不用：不给对方留余量"); ok(!f.includes("对方超出的部分不放新任务") && !f.includes("近 7 天"), "说好不用时说明句前后矛盾：" + f);
    run(O, `POP.away = false; borrowSync()`); has(run(O, `document.getElementById("bfsay").innerHTML`), "近 7 天", "取消勾后说明句没跟上");
    run(O, `POP = null; borrowAct("bedit", "srv-b")`); ok(run(O, "POP.away") === true, "改约定时说好不用该按现在的借用勾着");
    run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, away: true}`);
    run(O, `POP.away = true; POP.until = ""; borrowSync()`);
    ok(run(O, `document.getElementById("bfaway").disabled && !document.getElementById("bfawayno").hidden`), "约定时间清空后说好不用该灰掉");
    const kw = run(O, `keepText({vram: 2, ram: 7.7, cpu: 1.7, hold: true, away: ${until}})`);
    has(kw, `对方说好 ${run(O, `tsNear(${until})`)} 前不用：不给对方留余量`); ok(!kw.includes("给对方留显存"), "说好不用时不该再写留多少");
    const bsa = run(O, `const k0 = D.hosts[1].borrow.keep; D.hosts[1].borrow.keep = {...k0, away: ${until}}; const r = borrowSec(D.fleet.servers.find(s => s.id === "srv-b")); D.hosts[1].borrow.keep = k0; r`);
    has(bsa, `说好不用</span><span>${run(O, `tsNear(${until})`)} 前不用，不给对方留余量`, "抽屉里说好不用的一行"); clean(bsa, "说好不用的借用抽屉");
    ok(run(O, 'whenT("") === null && !whenPast("") && whenPast("T15:25") && whenHalf("T15:25") && !whenHalf("") && !whenHalf(dtLocal(D.generated))'), "whenT / whenPast / whenHalf");
    // 改优先的到期也是同一个控件（compact 简洁模式）：默认无期限 + 快捷预设，点自定义时刻展开原生控件并拦截停在现在
    run(O, `POP = null; schedAct("f", "proj-b")`); ok(run(O, "POP.until") === "" && run(O, "POP.wpreset") === 0, "优先的到期简洁模式缺省应是无期限");
    const sc0 = run(O, "schedCard()");
    has(sc0, 'data-preset="2"'); has(sc0, 'data-preset="24"'); has(sc0, 'data-wq="custom"'); ok(!sc0.includes(`id="schu"`), "未点自定义时刻时不展开原生控件");
    run(O, `whenTap({wq: "custom"})`);
    const sc = run(O, "schedCard()");
    has(sc, `id="schu" class="when-in when-d"`); has(sc, `id="schu-h"`); has(sc, ">无期限<"); has(sc, "请选一个将来的时刻"); clean(sc, "优先的到期");
    run(O, `SF = 0; fetch = () => { SF++; return new Promise(() => {}); }; schedAct("fgo", "proj-b")`); ok(run(O, "SF") === 0, "优先停在「现在」还发了请求");
    run(O, `whenTap({wq: "clr"}); schedAct("fgo", "proj-b")`); ok(run(O, "SF") === 1, "无期限的优先没发出去");
    has(run(O, 'POP = {k: "sf", id: "proj-b", until: ""}; schedCard()'), "无期限：用完点「撤销优先」");
    // 优先的到期：规则一句、小标签的悬停、临时指令表都经 tsNear（今天的只写时分）
    const sn = NOW + 120, sd = new Date(sn * 1000).toDateString() === new Date().toDateString();
    const sc2 = run(O, `POP = null; D.sched.projects[0].focus = {until: ${sn}}; schedCard()`);
    has(sc2, `（到 ${run(O, `tsNear(${sn})`)}）`, "规则一句"); has(tips(sc2), `到 ${run(O, `tsNear(${sn})`)}`, "优先小标签的悬停");
    const ot = run(O, `ovrTable([{kind: "focus", target: "proj-a", until: ${sn}, h: D.hosts[0]}], true)`); has(ot, `<td class="sm" data-label="到期">${run(O, `tsNear(${sn})`)}</td>`, "临时指令表的到期");
    if (sd) for (const [s, w] of [[sc2, "规则一句"], [ot, "临时指令表"]]) ok(!s.includes(run(O, `ts(${sn})`)), w + "：今天的还写月-日");
    // 恶意字符串：对方名字进了表单
    const E = ovCtx(OVE, RRE);
    for (const s of run(E, "D.fleet.servers.map(s => s.id)")) clean(run(E, `POP = {k: "bor", id: ${JSON.stringify(s)}, sel: new Set(), until: dtLocal(${T}), ok: false, light: true}; borrowForm(srvById(${JSON.stringify(s)}))`), "恶意快照的借用表单 " + s);
  });
  t("overview", "保活看门狗：保活被拉起进主机告警，借用抽屉列出暂停着的与可能的看门狗", () => {
    has(run(O, "alertsOf(D.hosts[1]).map(a => a.msg)").join("\n"), "GPU 保活在任务运行中被拉起 1 次（1 小时内，最近");
    ok(!run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").some(a => a.includes("保活")), "没被拉起的主机不该有保活告警");
    const bs = run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(bs, "暂停着（还卡时恢复）：PID 4242（bash keepalive_final_check.sh：提到保活程序，在循环里）"); has(bs, "找到、没动：PID 4300");
    clean(bs, "借用抽屉的看门狗");
  });

  t("overview", "保活停不下来（#102）：worker 要卡时停保活一直没停成，借来的主机给用户一条告警，写明原因与该找谁", () => {
    const al = run(O, "alertsOf(D.hosts[1])").filter(a => a.msg.includes("GPU 保活停不下来"));
    ok(al.length === 1 && al[0].to === "user", "停不了的保活该给用户一条告警");
    has(al[0].msg, "（ka.sh stop 退出码 1：另一个调用者正持着锁，");
    has(al[0].msg, "起 160 次），任务和它同卡分算力、少了它占的显存；请 OWNER 停掉它或查 ka.sh");
  });
  t("overview", "独立主机分类与域隔离（#114）：主机表与主机页显「独立」标签、不显集群共享盘条、外平台保留到期提醒并隐藏续租按钮、管理抽屉禁跨独立机搬登记", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ext, {
      id: "ext-1", label: "ext-1（外租机）", platform: null, platform_kind: "other", share: "private", standalone: true,
      lease_end: NOW + 5 * H, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, home: ["local", "ext-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "lifetime", text: "外租限时", tip: "外平台租用，看板仅做租期提醒"}, {k: "disk", text: "本机盘", tip: "独立工作盘，不挂集群共享盘"}],
    });
    const ext2 = JSON.parse(JSON.stringify(ext));
    Object.assign(ext2, {id: "ext-2", label: "ext-2（自有机）", platform_kind: "none", lease_end: null,
      caps: {...ext.caps, home: ["local", "ext-2"], lifetime: "owned", deadline: false, platform_ops: "none"},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘，不挂集群共享盘"}]});
    S.hosts.push(ext, ext2);
    S.regs.push(
      {host: "ext-1", label: "ext-1（外租机）", state: "active", returned: null, home: "~/.local/share/labmon/work/labmon", standalone: true, stale: false, t: NOW - 4,
        queues: [{root: "/home/u/work/projects/proj-a", jobs: "queues/q.txt", project: "proj-a", stop: "boundary", gpus: null, empty: false}]},
      {host: "ext-2", label: "ext-2（自有机）", state: "active", returned: null, home: "~/.local/share/labmon/work/labmon", standalone: true, stale: false, t: NOW - 4, queues: []},
    );
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "含独立主机的总览");
    has(home, "ext-1（外租机）");
    has(home, ">外租限时</span>");
    has(home, ">本机盘</span>");
    has(home, "请在外平台手动续租或提前迁移任务");
    const hp = page(C, "#/host/ext-1");
    clean(hp, "外平台独立主机页");
    has(hp, ">外租限时</span>");
    has(hp, ">本机盘</span>");
    ok(!hp.includes("预备续租"), "外平台独立主机不应显示预备续租按钮");
    // 两台独立主机即使 home 字符串相同，regTo 也不允许互搬登记，且 adoptSrc 返回 null
    ok(run(C, 'regTo(D.regs.find(x => x.host === "ext-1"), "proj-a").length') === 0, "独立主机不应列出可搬目标");
    ok(run(C, 'regTo(D.regs.find(x => x.host === "srv-a"), "proj-a").every(x => x.id !== "ext-1" && x.id !== "ext-2")'), "共享主机不应把独立主机列为可搬目标");
    ok(run(C, 'adoptSrc(D.hosts.find(x => x.id === "ext-2"))') === null, "独立主机不应触发跨机接上项目");
    const mg = page(C, "#/p/proj-a/manage");
    clean(mg, "含独立主机的项目管理抽屉");
    has(tips(mg), "独立主机不共享 worker 目录，不能把登记搬到别的主机");
  });
  t("overview", "独立主机本地工作盘、磁盘闸门、可回收目录与外部主机右侧抽屉（#114 P2）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    const wd = {
      host: "ext-4090", label: "ext-4090（外租）",
      root: "/home/u/.local/share/labmon/work", free: 8 * 2 ** 30, total: 500 * 2 ** 30, used: 492 * 2 ** 30, work_b: 120 * 2 ** 30,
      warn_gb: 20, stop_gb: 10, quota_gb: 200, low: true, quota_warn: false,
      disk_gate: {on: true, why: "本地盘可用空间不足：剩 8.0 GiB（低于停止线 10 GiB）", free_gb: 8.0, stop_gb: 10, recover_gb: 12},
      dirs: [
        {u: "projects/proj-a", name: "proj-a", p: "proj-a", b: 80 * 2 ** 30, d24: 4 * 2 ** 30, m: NOW - 3600},
        {u: "projects/old-exp", name: "old-exp", p: "old-exp", b: 30 * 2 ** 30, d24: 0, m: NOW - 20 * 86400},
        {u: "datasets", name: "datasets", p: null, b: 10 * 2 ** 30, d24: null, m: null},
      ],
      projects: {"proj-a": {b: 80 * 2 ** 30, d24: 4 * 2 ** 30, m: NOW - 3600}, "old-exp": {b: 30 * 2 ** 30, d24: 0, m: NOW - 20 * 86400}},
      common: {datasets: 10 * 2 ** 30},
      reclaimable: [{u: "projects/old-exp", path: "/home/u/.local/share/labmon/work/projects/old-exp", project: "old-exp", kind: "project", b: 30 * 2 ** 30, idle_days: 20, m: NOW - 20 * 86400}],
      pending: 0, t: NOW - 60,
    };
    Object.assign(ext, {
      id: "ext-4090", label: "ext-4090（外租）", platform: null, platform_kind: "other", share: "private", standalone: true,
      owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, lw: null, work_disk: wd, lease_end: NOW + 5 * 86400, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, home: ["local", "ext-4090"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
    });
    ext.status.disk_gate = wd.disk_gate;
    S.hosts.push(ext);
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "含本地工作盘与闸门的总览");
    has(el(C, "side").innerHTML, 'href="#/hosts"');
    has(home, "暂停接新");
    has(home, "本地盘可用空间不足");
    C.RTAB = "lw";
    const hp = page(C, "#/host/ext-4090");
    clean(hp, "独立主机本地工作盘与选项卡");
    has(hp, "本地工作盘");
    has(hp, "已暂停放新任务");
    has(hp, "绝不自动删除");
    has(hp, "可回收");
    ok(!hp.includes("labmon worker clean ext-4090"), "本地工作盘不应再展示 labmon worker clean 复制命令");
    has(hp, "预览清理缓存");
    has(hp, "编辑配置");
    ok(!hp.includes("续租会清空"), "独立主机资源卡与工作盘不应出现续租清空提示");
    // 打开接入主机抽屉（默认个人电脑 → Agent；切外部服务器 → SSH 零私钥上传）
    const drw = page(C, "#/ext/new");
    clean(drw, "接入主机右侧抽屉");
    has(drw, "接入主机");
    has(drw, "保存并生成 Agent 令牌");
    run(C, 'extSegAct("ai_group", "server")');
    const drwSrv = el(C, "drwp").innerHTML;
    has(drwSrv, "保存并生成公钥");
    has(drwSrv, "零私钥上传");
    // 旧路由 #/fleet/standalone 回退总览（独立主机已并入统一主机列表）；「我的账号（#/me）」使用统一我的算力表
    const stPage = page(C, "#/fleet/standalone");
    clean(stPage, "旧独立主机路由回退总览");
    has(stPage, "ext-4090（外租）");
    const me = page(C, "#/me");
    clean(me, "我的账号收口");
    ok(!me.includes("我的外部主机"), "#/me 收口后不应再包含我的外部主机区块");
    // 恶意字符串转义检查
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "ext-4090").work_disk.root = "/work/" + BAD;
    SE.hosts.find(x => x.id === "ext-4090").work_disk.disk_gate.why = "原因" + BAD;
    SE.hosts.find(x => x.id === "ext-4090").status.disk_gate.why = "原因" + BAD;
    const CE = ovCtx(SE, RR);
    CE.RTAB = "lw";
    clean(page(CE, "#/host/ext-4090"), "恶意 work_disk 转义");
    const tmp = SE.hosts.find(x => x.id === ext.id);
    tmp.status.disk_gate = {on: true, tmp: true};
    tmp.work_disk = null;
    has(page(ovCtx(SE, RR), "#/host/" + ext.id), "本地临时盘 inode 不足或不可写");
    // 项目页 storageChip 独立主机分支
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.storage = {...(PS.storage || {}), standalone: {"srv-a": {root: "/home/u/work", b: 12 * 2 ** 30, d24: 2 ** 30, free: 8 * 2 ** 30, total: 500 * 2 ** 30, warn_gb: 20, stop_gb: 10, low: true, disk_gate: wd.disk_gate, reclaimable: wd.reclaimable}}};
    const PC = mkCtx(pgSrc, PS, {filename: "page.js"});
    const ph = run(PC, "resourcesCard()");
    clean(ph, "项目页独立主机 storageChip");
    has(ph, "本地工作盘");
    has(ph, "闸门");
  });

  t("overview", "WSL2 外部占卡暂停放行、共享模式、不报异常与抽屉 9p 路径提醒（#114 P3）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const wsl = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(wsl, {
      id: "wsl-4090", label: "WSL2-4090", platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: "amy", lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
    });
    wsl.status = {
      ...wsl.status,
      running: [], external: [], gpu_procs: [],
      kafight: null, throttle: null, keepalive: {}, disk_gate: null, gate: null,
      info: {
        ...wsl.status.info,
        wsl: true,
        gpus: [{i: 0, uuid: "GPU-wsl-0", name: "RTX 4090", used: 6400, total: 24576, util: 35,
                unacct_mb: 6400, unacct_busy: true, unacct_why: "外部未归因显存 6.2 GiB（≥ 1.5 GiB）"}],
      },
      room: {gpus: {"GPU-wsl-0": 18176}, unacct: ["GPU-wsl-0"], ram: 48.0, cpu: 12.0, cpu_cap: 16},
      waiting: [{project: "proj-a", name: "wsl_s1", root: "/home/u/work/projects/proj-a", queue: "jobs.txt",
                 since: NOW - 120, why: "外部（如宿主机）占卡暂停放行（GPU 0 约 6.2 GiB，本环境不可见其进程，释放后自动恢复）",
                 pos: {n: 1, puse: 1.0, focus: false, ratio: 1.0}}],
    };
    S.hosts.push(wsl);
    const C = ovCtx(S, RR);
    // 外部占卡暂停属于正常让路，绝不进 alertsOf 告警
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "wsl-4090"))').length === 0, "外部占卡暂停不应触发 alertsOf 告警");
    const home = page(C, "#/");
    clean(home, "WSL2 外部占卡总览");
    has(home, "外部占卡");
    has(home, "外部（如宿主机）占卡暂停放行");
    const hp = page(C, "#/host/wsl-4090");
    clean(hp, "WSL2 外部占卡主机页");
    has(hp, "外部占卡暂停放行");
    has(tips(hp), "默认整卡暂停放新任务且不杀已跑任务，释放后自动恢复");
    // allow_shared_gpu 开启时：不在 room.unacct，显示可放与“外部占 X.X GiB”，不写暂停放行
    const S2 = JSON.parse(JSON.stringify(S));
    S2.hosts.find(x => x.id === "wsl-4090").status.room.unacct = [];
    const hpShared = page(ovCtx(S2, RR), "#/host/wsl-4090");
    clean(hpShared, "WSL2 共享模式主机页");
    has(hpShared, "外部占 6.3 GiB");
    ok(!hpShared.includes("外部占卡暂停放行"), "共享模式不应显示暂停放行徽章");
    // 外部主机抽屉：allow_shared_gpu、allow_outside_root 开关与 /mnt/[a-z]/ 9p 性能风险提示
    const drw = page(C, "#/ext/new");
    clean(drw, "外部主机抽屉含 allow_shared_gpu 与 allow_outside_root");
    has(drw, 'data-extf="allow_shared_gpu"');
    has(drw, 'data-extf="allow_outside_root"');
    has(drw, "runs/");
    ok(!drw.includes("9p 挂载"), "默认 ext4 路径不应显示 9p 警告");
    run(C, 'ME = {admin: true, name: "boss", write: true, ops: true}; EXT.form.allow_outside_root = true; EXT.form.host_mode = "public"; EXT.form.owner = ""; render(false)');
    const drwAor = el(C, "drwp").innerHTML;
    clean(drwAor, "外部主机抽屉开启 allow_outside_root 且公共主机提示");
    has(drwAor, 'data-extadv open');
    has(drwAor, "当前为多人共享/公共主机，非机主成员始终受目录围栏约束");
    // 私有主机开启 allow_outside_root 后被管理员通过可视化芯片勾选共享成员或切到公共固定机：自动复位 allow_outside_root 为 false
    run(C, 'EXT.form.host_mode = "personal"; EXT.form.owner = "amy"; EXT.form.users = []; EXT.form.allow_outside_root = true; render(false)');
    ok(!el(C, "drwp").innerHTML.includes("当前为多人共享/公共主机"), "私有个人主机不应显示多人共享提醒");
    run(C, 'userPickerToggle("users", "bob", "multi")');
    ok(run(C, "EXT.form.allow_outside_root") === false, "管理员把私有主机改为多人共享时应自动复位 allow_outside_root");
    run(C, 'EXT.form.host_mode = "personal"; EXT.form.owner = "amy"; EXT.form.users = []; EXT.form.allow_outside_root = true; extSegAct("host_mode", "public")');
    ok(run(C, "EXT.form.allow_outside_root") === false, "管理员切到公共固定机时应自动复位 allow_outside_root");
    run(C, 'ME = null; render(false)');
    run(C, 'EXT.form.data_root = "/mnt/c/labmon/work"; render(false)');
    const drwMnt = el(C, "drwp").innerHTML;
    clean(drwMnt, "抽屉 /mnt/c 提醒");
    has(drwMnt, "9p 挂载");
    run(C, 'EXT.form.data_root = "/mnt/data/labmon"; render(false)');
    ok(!el(C, "drwp").innerHTML.includes("9p 挂载"), "/mnt/data 不是 Windows 盘符挂载，不应误报");
    // 恶意字符串在 unacct_why 里必须转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "wsl-4090").status.info.gpus[0].unacct_why = "占卡" + BAD;
    const CE = ovCtx(SE, RR);
    clean(page(CE, "#/"), "WSL2 恶意 unacct_why 总览");
    clean(page(CE, "#/host/wsl-4090"), "WSL2 恶意 unacct_why 主机页");
    // 项目页 resourcesCard：展示外部占卡徽标与悬停说明
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.hosts[0].gpus[0].unacct_mb = 6400;
    PS.hosts[0].gpus[0].unacct_paused = true;
    const ph = run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()");
    clean(ph, "项目页外部占卡 resourcesCard");
    has(ph, "外部占卡");
    has(tips(ph), "外部（如宿主机）占卡暂停放行");
  });
  t("overview", "逐卡显存归属对照：unknown/unavailable 中性展示、external 保留警告与 null 显存不写 0（#1443 PR 3b）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mkHost = (id, g, roomUnacct, jobs = [], done = []) => {
      const h = JSON.parse(JSON.stringify(OV.hosts[0]));
      Object.assign(h, {id, label: id, standalone: true, owner: "amy", lw: null, work_disk: null, borrow: null, lend: null, done});
      h.status = {...h.status, running: jobs, external: [], gpu_procs: [], waiting: [],
        info: {...h.status.info, wsl: true, gpus: Array.isArray(g) ? g : [g]},
        room: {gpus: {}, unacct: roomUnacct, ram: 32, cpu: 8, cpu_cap: 8}};
      return h;
    };
    const unkJob = {name: "wsl_train_s1", project: "proj-a", root: "/w/proj-a", queue: "jobs.txt", pid: 4100, t0: NOW - 600,
      gpus: ["U0"], est: {ram: 4, vram: 12, src: "默认"}, acct: {ram: 4, vram: 12288, cpu: 2},
      use: {vram: null, vram_peak: null, ram: 2.0, ram_peak: 2.5, cores: 1.5, nproc: 1}};
    S.hosts.push(
      mkHost("wsl-unknown", {i: 0, uuid: "U0", name: "RTX 4090", used: 12800, total: 24576, util: 72, unacct_kind: "unknown", unacct_mb: 12800, unacct_busy: false, unacct_why: "有运行任务，当前环境无法获取完整的逐进程显存"}, [], [unkJob], [{name: "wsl_eval_s0", project: "proj-a", rc: "0", min: 10, t0: NOW - 1200, t1: NOW - 600, root: "/w/proj-a", queue: "jobs.txt", vram_peak: null}]),
      mkHost("wsl-shared", {i: 0, uuid: "U0", name: "GPU", used: 11216, total: 24576, util: 70, unacct_kind: "card_only", unacct_mb: 11216}, [], [unkJob, {...unkJob, name: "second", pid: 4101}]),
      mkHost("wsl-external", {i: 0, uuid: "E0", name: "RTX 4090", used: 6400, total: 24576, util: 35, unacct_kind: "external", unacct_mb: 6400, unacct_busy: true, unacct_why: "外部未归因显存 6.2 GiB"}, ["E0"]),
      mkHost("wsl-unavail", [
        {i: 0, uuid: "A0", name: "RTX 4090", used: 8192, total: 24576, util: 10, unacct_kind: "unavailable", unacct_mb: 0, unacct_busy: false, unacct_why: "GPU 进程查询失败"},
        {i: 1, uuid: "A1", name: "RTX 4090", used: 4096, total: 24576, util: 5, unacct_kind: "unavailable", unacct_mb: 4096, unacct_busy: false, unacct_why: "GPU 进程查询失败"},
      ], ["A1"]),
    );
    const C = ovCtx(S, RR);
    const mixed = run(C, 'gpuUnsplitBadges(["unknown", "card_only"].map(unacct_kind => gpuUnacctInfo(null, {unacct_kind})), t("member.home_proc_hidden"))');
    has(mixed, "仅整卡显存"); has(mixed, "进程不可见");
    const shared = page(C, "#/host/wsl-shared");
    has(run(C, 'hostNowSec(D.hosts.find(h => h.id === "wsl-shared"))'), "仅整卡显存");
    const solo = run(C, `(() => {
      const h = JSON.parse(JSON.stringify(D.hosts.find(h => h.id === "wsl-unknown")));
      h.status.info.gpus = [{uuid: "U0", used: 11216, total: 24576, vram_est_mb: 10416}];
      h.status.running[0].use.vram_by = {U0: 10416};
      h.status.gpu_procs = [{uuid: "U0", owner: "job", mb: 0}];
      return poolVramState({online: true}, h);
    })()`);
    ok(solo.extMb === 0 && solo.unknownMb === 800, "独用估算和桌面基线不计外占");
    has(shared, "仅整卡显存"); has(shared, "同卡多任务无法拆分逐任务显存");
    ok(!shared.includes("进程不可见") && !shared.includes("外部占卡"), "拼卡只显示整卡提示");
    const en = ovCtx(S, RR);
    run(en, 'ME = {...ME, lang: "en", resolved_lang: "en"}');
    const english = page(en, "#/host/wsl-shared");
    has(english, "Card VRAM only"); has(english, "scheduling uses remaining card VRAM");
    const hpU = page(C, "#/host/wsl-unknown");
    clean(hpU, "unknown 主机页");
    has(hpU, "var(--vram-unknown)"); has(hpU, "hatch-soft"); has(hpU, "进程不可见"); has(hpU, "未归属");
    ok(!hpU.includes("外部占卡") && !hpU.includes("宿主机占卡暂停") && !hpU.includes("b-warn\">进程不可见"), "unknown 不应误报外部占卡或告警样式");
    const jTblU = run(C, 'jobsTable(D.hosts.find(h => h.id === "wsl-unknown").status.running.map(j => ({...j, h: D.hosts.find(h => h.id === "wsl-unknown")})), false)');
    const dTblU = run(C, 'doneTable(D.hosts.find(h => h.id === "wsl-unknown").done, false)');
    has(jTblU, '— <span class="mut">/ —</span>'); ok(!/(?:^|[^\d.])0(?:\.0)?\s*GiB/.test(jTblU), "use.vram=null 不应显示 0 GiB");
    has(dTblU, '<td class="r" data-label="显存峰值">—</td>'); ok(!/(?:^|[^\d.])0(?:\.0)?\s*GiB/.test(dTblU), "vram_peak=null 不应显示 0 GiB");
    ok(!hpU.includes("NaN") && !hpU.includes("undefined"), "unknown 主机页不应出现 NaN/undefined");
    const hpE = page(C, "#/host/wsl-external");
    has(hpE, "var(--warn)"); has(hpE, "外部占卡暂停放行"); has(hpE, "b-warn");
    const hpA = page(C, "#/host/wsl-unavail");
    clean(hpA, "unavailable 主机页");
    has(hpA, "var(--vram-unavail)"); has(hpA, "查询失败"); has(hpA, "查询失败 · 维持暂停");
    ok(!hpA.includes("外部占卡"), "unavailable 不应误报外部占卡");
    const fleetU = run(C, 'hostNowSec(D.hosts.find(h => h.id === "wsl-unknown"))');
    has(fleetU, "var(--vram-unknown)"); has(fleetU, "进程不可见"); ok(!fleetU.includes("外部占卡"), "fleet 抽屉 unknown 不应误报外部占卡");
    const fleetA = run(C, 'hostNowSec(D.hosts.find(h => h.id === "wsl-unavail"))');
    has(fleetA, "查询失败"); ok(!fleetA.includes("外部占卡"), "fleet 抽屉 unavailable 不应误报外部占卡");
    const pv = run(C, `(() => {
      const vu = poolVramState({online: true}, D.hosts.find(h => h.id === "wsl-unknown"));
      const va = poolVramState({online: true}, D.hosts.find(h => h.id === "wsl-unavail"));
      return {vu, va, segsU: poolVramSegs(vu.totMb, vu.byProj, vu.otherMb, vu.extMb, true, () => "var(--accent)", vu.unknownMb, vu.unavailMb),
        segsA: poolVramSegs(va.totMb, va.byProj, va.otherMb, va.extMb, true, () => "var(--accent)", va.unknownMb, va.unavailMb)};
    })()`);
    ok(pv.vu.extMb === 0 && pv.vu.unknownMb === 12800 && pv.segsU.some(s => s.bg === "var(--vram-unknown)" && s.label.includes("未归属")), "池水位条 unknown 应归入未归属");
    ok(pv.va.extMb === 0 && pv.va.unavailMb === 12288 && pv.segsA.some(s => s.bg === "var(--vram-unavail)" && s.label.includes("查询失败")), "池水位条 unavailable 应归入查询失败");
    // R1 P2 回归：unavailable 保留历史差额 12288 MiB 但当前物理已用仅 1024 MiB 时，显存条钳制到 <= 1/24 且提示保留历史值
    const Sdrop = JSON.parse(JSON.stringify(S));
    const hd = Sdrop.hosts.find(h => h.id === "wsl-unavail");
    hd.status.info.gpus = [{i: 0, uuid: "A0", name: "RTX 4090", used: 1024, total: 24576, util: 0, unacct_kind: "unavailable", unacct_mb: 12288, unacct_busy: false, unacct_why: "GPU 进程查询失败"}];
    hd.status.room.unacct = ["A0"];
    const CD = ovCtx(Sdrop, RR);
    const dropRes = run(CD, `(() => {
      const h = D.hosts.find(x => x.id === "wsl-unavail");
      const info = gpuUnacctInfo(h, h.status.info.gpus[0]);
      const gsegs = gpuSegs(h, h.status.info.gpus[0]).segs;
      const pvD = poolVramState({online: true}, h);
      const blk = hostGpuBlock(h, h.status.info.gpus);
      const fn = hostNowSec(h);
      return {info, gsegs, pvD, blk, fn};
    })()`);
    const maxPct = 100 * 1024 / 24576 + 0.01;
    ok(dropRes.info.mb === 12288 && dropRes.info.barMb === 1024 && dropRes.info.tip.includes("12.0 GiB"), "barMb 应钳制到 1024 MiB，提示保留历史 12.0 GiB：" + JSON.stringify(dropRes.info));
    ok(dropRes.gsegs.length === 1 && dropRes.gsegs[0].w <= maxPct, "gpuSegs 查询失败色块不得超物理已用：" + JSON.stringify(dropRes.gsegs));
    ok(dropRes.pvD.unavailMb === 1024 && dropRes.pvD.usedMb === 1024 && dropRes.pvD.extMb === 0, "poolVramState 不得超物理已用：" + JSON.stringify(dropRes.pvD));
    const blkW = Number((dropRes.blk.match(/bar-fill"[^>]*width:([\d.]+)%/) || [])[1] || 0);
    ok(blkW > 0 && blkW <= maxPct, "hostGpuBlock 显存条不得超 1/24：" + dropRes.blk);
    const fnVram = dropRes.fn.slice(dropRes.fn.indexOf("显存</span>"));
    const fnW = Number((fnVram.match(/bar-fill"[^>]*width:([\d.]+)%/) || [])[1] || 0);
    ok(fnW > 0 && fnW <= maxPct, "hostNowSec 显存条不得超 1/24：" + fnVram.slice(0, 300));
  });
  t("overview", "逐卡显存归属项目页与 XSS 转义：pid=null 不写 PID null、unknown 不计入告警台数（#1443 PR 3b）", () => {
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.hosts[0].gpus = [{index: 0, uuid: "U0", name: "RTX 4090", util: 72, mem_used: 12800, mem_total: 24576, temp: 60, power: 200, power_limit: 450,
      unacct_kind: "unknown", unacct_mb: 12800, unacct_busy: false, unacct_why: "说明" + BAD}];
    PS.hosts[0].gpu_procs = [{pid: null, cmd: "", mem: 6400, gpu_uuid: "U0"}];
    const PC = mkCtx(pgSrc, PS, {filename: "page.js"});
    const phU = run(PC, "resourcesCard()");
    clean(phU, "项目页 unknown resourcesCard");
    has(phU, "进程不可见"); has(tips(phU), "未核实归属进程");
    ok(!phU.includes("外部占卡") && !phU.includes("PID null") && !phU.includes("NaN") && !phU.includes("undefined"), "项目页 unknown 不应误报外部占卡或 PID null");
    const kpiU = run(PC, "(() => { const m = {}; kpiMemCard(m, D.hosts[0].gpus.map(g => ({...g, host: D.hosts[0]})), {multi: false, gpuSum: false, gname: g => 'GPU' + g.index, dot: (_, s) => s, runN: 1}); return m.mem.body; })()");
    has(kpiU, "未核实归属进程"); has(kpiU, "var(--vram-unknown)");
    ok(!kpiU.includes("PID null") && !kpiU.includes("外部占卡"), "KPI 显存详情不应显示 PID null 或外部占卡");
    const phShared = run(PC, 'D.hosts[0].gpus[0].unacct_kind = "card_only"; resourcesCard()');
    has(phShared, "仅整卡显存"); has(tips(phShared), "按整卡剩余显存正常调度");
    // 4 台以上主机折叠汇总：仅 unknown 不算告警，external 暂停才计入告警台数
    const PS4 = JSON.parse(JSON.stringify(PJ));
    while (PS4.hosts.length < 4) PS4.hosts.push({...JSON.parse(JSON.stringify(PS4.hosts[0])), id: "h-extra-" + PS4.hosts.length, label: "H" + PS4.hosts.length, ok: true, stale: false, mounts: [], gpus: [{index: 0, uuid: "UX", name: "RTX 4090", util: 10, mem_used: 4000, mem_total: 24576, unacct_kind: "unknown", unacct_mb: 4000, unacct_paused: true}]});
    const foldU = run(mkCtx(pgSrc, PS4, {filename: "page.js"}), "resourcesCard()");
    ok(!foldU.includes("台有告警"), "unknown 不应计入项目页折叠告警台数");
    // 项目页 R1 P2 回归：unavailable 保留 12 GiB 历史差额而物理已用仅 1 GiB 时，KPI 显存条钳制到 <= 1/24 且提示保留历史值
    const PSd = JSON.parse(JSON.stringify(PJ));
    PSd.hosts[0].gpus = [{index: 0, uuid: "A0", name: "RTX 4090", util: 0, mem_used: 1024, mem_total: 24576, unacct_kind: "unavailable", unacct_mb: 12288, unacct_paused: true, unacct_why: "GPU 进程查询失败"}];
    PSd.hosts[0].gpu_procs = [];
    const PCd = mkCtx(pgSrc, PSd, {filename: "page.js"});
    const resPd = run(PCd, "resourcesCardInner()");
    const kpiPd = run(PCd, "(() => { const m = {}; kpiMemCard(m, D.hosts[0].gpus.map(g => ({...g, host: D.hosts[0]})), {multi: false, gpuSum: false, gname: g => 'GPU' + g.index, dot: (_, s) => s, runN: 0}); return m.mem.body; })()");
    has(resPd, "1.0 GiB"); has(tips(resPd), "12.0 GiB");
    const kpiW = Number((kpiPd.match(/flex:([\d.]+)/) || [])[1] || 0);
    ok(kpiW > 0 && kpiW <= 100 * 1024 / 24576 + 0.01, "项目页 KPI 查询失败显存条不得超 1/24：" + kpiPd);
  });
  t("overview", "macOS Apple Silicon MPS 逻辑卡、统一内存与桌面留核渲染（#114 P4）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mac = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(mac, {
      id: "mac-m4", label: "MacBook-M4", platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: "amy", lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
    });
    mac.status = {
      ...mac.status,
      running: [], external: [], gpu_procs: [],
      kafight: null, throttle: null, keepalive: {}, disk_gate: null, gate: null,
      info: {
        os: "darwin", nproc: 10, cpu_quota: 8.0, cpu_quota_src: "macos_default", cpu_used: 1.8, started: NOW - 86400,
        mem: {limit: 16.0, used: 10.2, anon: 9.4, src: "vm_stat"},
        gpus: [{i: 0, uuid: "mps-0", name: "Apple M4 (MPS)", backend: "mps", total: 10649.6, used: 3891.2, free: 6758.4, util: null}],
        disk: [{path: "/Users/u/work", free: 180.0, total: 460.0, kind: "local"}],
      },
      room: {gpus: {"mps-0": 6758.4}, unacct: [], ram: 6.6, cpu: 8.0, cpu_cap: 8},
      waiting: [],
    };
    S.hosts.push(mac);
    const C = ovCtx(S, RR);
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "mac-m4"))').length === 0, "Apple Silicon MPS 主机不应触发 alertsOf 误报");
    const home = page(C, "#/");
    clean(home, "macOS MPS 总览");
    has(home, "MacBook-M4");
    has(home, "MPS");
    const hp = page(C, "#/host/mac-m4");
    clean(hp, "macOS MPS 主机页");
    has(hp, "显存（MPS）");
    has(hp, "MPS 不采集实时利用率");
    has(hp, "内存（macOS）");
    has(tips(hp), "默认留 2 核给桌面");
    // 恶意芯片名必须转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "mac-m4").status.info.gpus[0].name = "Apple M4 " + BAD;
    clean(page(ovCtx(SE, RR), "#/"), "macOS MPS 恶意芯片名总览");
    clean(page(ovCtx(SE, RR), "#/host/mac-m4"), "macOS MPS 恶意芯片名主机页");
    // 项目页 resourcesCard：MPS 卡显示芯片名 chip，不出现 "—°C · — W"
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.hosts = [PS.hosts[0]];
    PS.hosts[0].gpus = [{index: 0, name: "Apple M4 (MPS)", backend: "mps", util: null, mem_used: 3891.2, mem_total: 10649.6, temp: null, power: null, power_limit: null}];
    PS.hosts[0].gpu_procs = [];
    const ph = run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()");
    clean(ph, "项目页 macOS MPS resourcesCard");
    has(ph, "MPS 显存");
    has(ph, "Apple M4 (MPS)");
    ok(!ph.includes("°C · "), "MPS 卡不应渲染温功耗 chip");
    // 恶意芯片名在项目页 chip 里也必须转义
    PS.hosts[0].gpus[0].name = "Apple M4 " + BAD;
    clean(run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()"), "项目页 MPS 恶意芯片名转义");
  });

  t("overview", "出站 HTTPS Agent 主机徽章、免 SSH 接入抽屉与资源上限（#402）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ag = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ag, {
      id: "lab-win-01", label: "实验室固定机-1", transport: "agent",
      platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: null, lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, link: "agent", home: ["local", "lab-win-01"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "客户端直连", tip: "经本机客户端主动连接看板，无需开放 SSH 端口"}],
    });
    S.hosts.push(ag);
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "Agent 主机总览页");
    has(home, "实验室固定机-1");
    // 总览紧凑模式只保留最多 1 个主类标识，完整能力胶囊（含「仅出站」）在卡片模式与主机页展示（#833）
    has(home, ">本机盘</span>", "总览紧凑行应保留最多 1 个主类标识");
    const agCard = run(C, 'hostCard(D.hosts.find(x => x.id === "lab-win-01"), {mode: "hosts"})');
    clean(agCard, "Agent 主机卡片");
    has(agCard, ">客户端直连</span>", "Agent 主机在卡片模式下应经 hostTags 显示统一「客户端直连」标签");
    has(tips(agCard), "经本机客户端主动连接看板，无需开放 SSH 端口");
    // 外部主机抽屉切到出站 Agent 模式：隐藏 SSH 输入、展示公共机授权用户、资源上限（防卡顿）与令牌引导
    const drw = page(C, "#/ext/new");
    clean(drw, "外部主机新增抽屉");
    has(drw, 'data-extseg="transport" data-val="agent"');
    has(drw, "资源上限（防卡顿）");
    has(drw, 'data-extf="mem_quota_gb"');
    has(drw, 'data-extf="vram_quota_gb"');
    run(C, 'EXT.form.transport = "agent"; EXT.agentTok = "lma_demo_token_once"; EXT.agentGuide = {install_cmd: "export LABMON_AGENT_TOKEN=...\\npython3 ~/.local/share/labmon/labmon_agent.py install", win_install_cmd: "$env:LABMON_AGENT_TOKEN=\'...\'\\npython \\"$HOME\\\\.local\\\\share\\\\labmon\\\\labmon_agent.py\\" install --url \'https://b\' --host \'win-pc\'"}; render(false)');
    const agDrw = el(C, "drwp").innerHTML;
    clean(agDrw, "出站 Agent 模式抽屉");
    has(agDrw, "保存并生成 Agent 令牌");
    has(agDrw, "客户端直连令牌（免开 SSH）");
    has(agDrw, "lma_demo_token_once");
    has(agDrw, "旧版回退");
    has(agDrw, "~/.local/share/labmon/labmon_agent.py");
    has(agDrw, "复制常驻安装命令");
    has(agDrw, "复制 Windows 安装命令");
    has(agDrw, "$env:LABMON_AGENT_TOKEN=");
    ok(!agDrw.includes("python -m labmon.labmon_agent"), "旧版回退不应出现误导性的 python -m labmon.labmon_agent 文案");
    ok(!agDrw.includes("data-extagdl") && !agDrw.includes("labmon update"), "仅有旧字段时不应渲染新 CLI / 下载区");
    has(agDrw, "算力池 → 共享主机");
    ok(!/data-extseg="user_scope"|成员调度权重/.test(agDrw));
    ok(!agDrw.includes('data-extf="users"') && !agDrw.includes('data-extf="owner"'), "彻底移除手输 owner/users 文本框");
    ok(!agDrw.includes('data-extf="ssh"'), "Agent 模式不应再显示 SSH 地址输入框");
    // 新契约（#1922）：已装 CLI 优先直展、未装 CLI 下载折叠备选、前台运行折叠、显示与复制逐字一致、缺失字段不渲染复制按钮
    const unesc = s => s.replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&gt;/g, ">").replace(/&lt;/g, "<").replace(/&amp;/g, "&");
    const newGuide = {
      download_path: "/api/client/agent.py",
      cli_install_cmd: "export LABMON_AGENT_TOKEN='tok''1'\nlabmon agent install --url 'https://b' --host 'h1'",
      win_cli_install_cmd: "$env:LABMON_AGENT_TOKEN='tok''1'\nlabmon agent install --url 'https://b' --host 'win-1'",
      cli_run_cmd: "export LABMON_AGENT_TOKEN='tok''1'\nlabmon agent run --url 'https://b' --host 'h1'",
      win_cli_run_cmd: "$env:LABMON_AGENT_TOKEN='tok''1'\nlabmon agent run --url 'https://b' --host 'win-1'",
      download_install_cmd: '(\n: "${LABMON_TOKEN:?请先设置看板只读令牌}" &&\ncurl -fSs -o ~/.local/share/labmon/labmon_agent.py.tmp \'https://b/api/client/agent.py\'\n)',
      win_download_install_cmd: '& {\nif (!$env:LABMON_TOKEN) { throw "请先设置看板只读令牌" }\n$dir = "$HOME\\.local\\share\\labmon"\n}',
      install_cmd: "legacy-should-be-hidden-unix",
      win_install_cmd: "legacy-should-be-hidden-win",
    };
    run(C, `EXT.agentGuide = ${JSON.stringify(newGuide)}; render(false)`);
    const newDrw = el(C, "drwp").innerHTML;
    clean(newDrw, "Agent 新契约抽屉");
    has(newDrw, "labmon update");
    has(newDrw, "复制安装命令");
    has(newDrw, "复制 Windows 命令");
    has(newDrw, "data-extagdl");
    ok(!/<details[^>]*data-extagdl[^>]*\bopen\b/.test(newDrw), "已装 CLI 存在时下载备选区默认折叠");
    ok(!/<details[^>]*data-extagrun[^>]*\bopen\b/.test(newDrw), "前台运行命令区默认折叠");
    has(newDrw, "Python 3.8+");
    has(newDrw, "curl");
    has(newDrw, "LABMON_TOKEN");
    has(newDrw, "LABMON_AGENT_TOKEN");
    ok(!/type="password"[^>]*LABMON_TOKEN|name="labmon_token"/i.test(newDrw), "前端不应索取看板只读令牌输入框");
    ok(!newDrw.includes("legacy-should-be-hidden-"), "新字段齐全时不应再渲染旧回退命令");
    ok(!newDrw.includes("python -m labmon.labmon_agent"), "新契约界面不应出现 python -m labmon.labmon_agent");
    // 校验每组命令的 data-copy 与 <code> 显示内容完全一致（含换行、引号、反斜杠）
    const pairs = [...newDrw.matchAll(/<button[^>]*data-copy="([^"]*)"[^>]*>[^<]*<\/button><\/div>\s*<code class="v"[^>]*>([\s\S]*?)<\/code>/g)];
    ok(pairs.length === 7, `预期 1 条令牌 + 6 条命令块，实际 ${pairs.length}`);
    for (const [k, raw] of [
      ["cli_install_cmd", newGuide.cli_install_cmd],
      ["win_cli_install_cmd", newGuide.win_cli_install_cmd],
      ["download_install_cmd", newGuide.download_install_cmd],
      ["win_download_install_cmd", newGuide.win_download_install_cmd],
      ["cli_run_cmd", newGuide.cli_run_cmd],
      ["win_cli_run_cmd", newGuide.win_cli_run_cmd],
    ]) {
      const hit = pairs.find(([, cp, txt]) => unesc(cp) === raw && unesc(txt) === raw);
      ok(!!hit, `${k} 显示与复制字符串应逐字一致`);
    }
    // 缺失字段不渲染对应复制按钮；仅有下载命令时下载区默认展开
    run(C, 'EXT.agDlOpen = false; EXT.agentGuide = {download_install_cmd: "dl-only", win_download_install_cmd: ""}; render(false)');
    const dlOnlyDrw = el(C, "drwp").innerHTML;
    clean(dlOnlyDrw, "Agent 仅下载命令抽屉");
    ok(/<details[^>]*data-extagdl[^>]*\bopen\b/.test(dlOnlyDrw), "缺少 cli_install_cmd 时下载区默认展开");
    has(dlOnlyDrw, "复制下载安装命令");
    ok(!dlOnlyDrw.includes("复制 Windows 下载安装命令") && !dlOnlyDrw.includes("复制安装命令") && !dlOnlyDrw.includes("data-extagrun"), "缺失或空字段不应渲染复制按钮");
    run(C, 'EXT.agentGuide = {}; render(false)');
    const emptyGuideDrw = el(C, "drwp").innerHTML;
    ok(!emptyGuideDrw.includes("复制安装命令") && !emptyGuideDrw.includes("复制下载安装命令") && !emptyGuideDrw.includes("复制常驻安装命令"), "空 agentGuide 不应渲染任何命令复制按钮");
    // 普通用户切到 Agent 模式：同样复用可视化选人芯片（共享给其他成员），无手输文本框
    const U = ovCtx(S, RR);
    run(U, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "public", entry_name: "公网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: []};');
    page(U, "#/ext/new");
    run(U, 'EXT.form.transport = "agent"; render(false)');
    const uDrw = el(U, "drwp").innerHTML;
    clean(uDrw, "普通用户出站 Agent 抽屉");
    has(uDrw, "共享给其他成员（可选）");
    has(uDrw, 'data-upick-box="users"');
    ok(!uDrw.includes('data-extf="users"') && !uDrw.includes('data-extf="owner"'), "普通用户抽屉不应出现手输 owner/users 文本框");
    has(uDrw, "个人主机，最多 3 台；可在下方选择共享给指定成员");
    // 恶意命令字符串与 download_path 转义
    run(C, 'EXT.agentTok = "lma_" + ' + JSON.stringify(BAD) + '; EXT.agentGuide = {download_path: "/api/" + ' + JSON.stringify(BAD) + ', cli_install_cmd: "cli " + ' + JSON.stringify(BAD) + ', download_install_cmd: "dl " + ' + JSON.stringify(BAD) + ', install_cmd: "cmd " + ' + JSON.stringify(BAD) + ', win_install_cmd: "ps " + ' + JSON.stringify(BAD) + '}; render(false)');
    clean(el(C, "drwp").innerHTML, "Agent 抽屉恶意令牌与命令转义");
  });
  t("overview", "主机页 worker 未运行时内网管理员显示「启动 worker」按钮与权限边界（#445）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const h0 = S.hosts[0];
    // 1. worker_up=true 时不显示「启动 worker」按钮
    const C0 = ovCtx(S, RR);
    run(C0, 'ME = {name: "boss", role: "admin", role_name: "管理员", admin: true, ops: true, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project", "deploy", "admin"], own: [], hosts: []};');
    const upHtml = page(C0, `#/host/${h0.id}`);
    clean(upHtml, "worker 运行中主机页");
    ok(!upHtml.includes('data-wstart='), "worker 运行中不应显示启动 worker 按钮");

    // 2. worker_up=false 且无 status（重启后尚未拉起）：内网管理员可见可点
    const S1 = JSON.parse(JSON.stringify(OV));
    S1.hosts[0].worker_up = false;
    S1.hosts[0].status = null;
    S1.hosts[0].error = null;
    S1.hosts[0].lan_off = false;
    const C1 = ovCtx(S1, RR);
    run(C1, 'ME = {name: "boss", role: "admin", role_name: "管理员", admin: true, ops: true, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project", "deploy", "admin"], own: [], hosts: []};');
    const downHtml = page(C1, `#/host/${h0.id}`);
    clean(downHtml, "worker 未运行主机页（内网管理员）");
    has(downHtml, `data-wstart="${h0.id}"`, "内网管理员在 worker 未运行时应看到启动 worker 按钮");
    has(downHtml, ">启动 worker</button>");
    ok(!downHtml.includes(`data-wstart="${h0.id}" disabled`), "主机在线时启动 worker 按钮应可点击");

    // 3. 主机离线时按钮存在但置灰禁用，防止误点
    run(C1, 'D.hosts[0].error = "Agent 心跳超时";');
    const offHtml = page(C1, `#/host/${h0.id}`);
    clean(offHtml, "主机离线时启动 worker 按钮");
    has(offHtml, `data-wstart="${h0.id}" disabled`, "主机离线时启动 worker 按钮应禁用");

    // 4. 公网入口管理员与普通用户对非本人外部主机均不显示（对齐后端 POST /api/worker/start 双路径鉴权）
    run(C1, 'D.hosts[0].error = null; ME.entry = "public"; ME.entry_name = "公网入口";');
    ok(!page(C1, `#/host/${h0.id}`).includes('data-wstart='), "公网入口管理员不应显示启动 worker 按钮");
    run(C1, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: []};');
    ok(!page(C1, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对集群主机不应显示启动 worker 按钮");

    // 5. #483：普通用户对本人名下未启动的独立外部主机（内网与公网入口）应显示「启动 worker」按钮；他人私有机与公共固定机严格隐藏
    const S2 = JSON.parse(JSON.stringify(S1));
    S2.hosts[0].standalone = true;
    S2.hosts[0].owner = "alice";
    S2.hosts[0].error = null;
    S2.hosts[0].lan_off = false;
    const C2 = ovCtx(S2, RR);
    run(C2, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "public", entry_name: "公网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: [D.hosts[0].id]};');
    const ownExtHtml = page(C2, `#/host/${h0.id}`);
    clean(ownExtHtml, "#483 普通用户本人外部主机页（公网）");
    has(ownExtHtml, `data-wstart="${h0.id}"`, "普通用户公网入口对本人未启动外部主机应显示启动 worker 按钮");
    run(C2, 'D.hosts[0].owner = "bob";');
    ok(!page(C2, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对他人私有外部主机绝不能显示启动 worker 按钮");
    run(C2, 'D.hosts[0].owner = null;');
    ok(!page(C2, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对公共固定机绝不能显示启动 worker 按钮");
  });

  t("overview", "普通用户共享主机脱敏渲染与他人占用展示（#442）", () => {
    const U = mkCtx(ctx.ovSrc, OVU, {hash: "#/", filename: "overview.js", me: USER_ME});
    U.RR = RR; U.RTAB = "done";
    run(U, `recs = q => ({rows: RR, gen: D.generated, more: true});
      ST.get = (k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d;`);
    const homeH = page(U, "#/");
    clean(homeH, "普通用户脱敏总览页");
    has(homeH, "他人占用", "普通用户总览页应展示他人匿名占用占位");
    const tlHome = el(U, "tlbox").innerHTML;
    clean(tlHome, "普通用户脱敏总览时间线");
    has(el(U, "tllegend").innerHTML, "他人占用", "时间线图例应展示他人占用");
    // 主机页：GPU/内存/CPU 分段条、任务表、记录卡均脱敏且不出现他人任务名或 PID undefined
    const hostH = page(U, "#/host/srv-a");
    clean(hostH, "普通用户脱敏主机页");
    has(hostH, "他人占用", "主机页资源条与任务表应展示他人占用");
    ok(!hostH.includes("PID undefined"), "脱敏外部进程不应出现 PID undefined");
    ok(!hostH.includes("beta_eval"), "主机页不应泄露他人任务名 beta_eval");
    ok(!hostH.includes("beta_train"), "主机页不应泄露他人任务名 beta_train");
    ok(!hostH.includes("beta_wait"), "主机页不应泄露他人等待任务名 beta_wait");
    // 匿名他人任务行不可展开（无 data-job 属性）
    const anonRows = (hostH.match(/<tr[^>]*><td><span class="nw"><span class="dot" style="background:var\(--faint\)"><\/span> <span class="mut">他人占用<\/span><\/span><\/td>/g) || []);
    ok(anonRows.length >= 1, "主机页运行表应含他人占用行");
    for (const row of anonRows) ok(!row.includes("data-job="), "匿名他人任务行不应有展开详情 data-job：" + row);
    // 展开记录卡各选项卡：done / ovr / queues / log 均不含他人项目/日志泄露
    for (const tab of ["done", "ovr", "queues", "log"]) {
      U.RTAB = tab;
      run(U, "render(false)");
      const h = el(U, "view").innerHTML;
      clean(h, "普通用户主机页记录卡 " + tab);
      ok(!h.includes("beta_eval") && !h.includes("beta_train"), `记录卡 ${tab} 不应泄露他人任务名`);
    }
  });

  registerHostSharing(ctx, makeHostSharingSetup(ctx));
  registerRenewAlertTier(ctx);

  ta("overview", "#780 统一主机抽屉交互、可点击面包屑、抽屉功能补强与 Colab 选项卡主次重构", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const extHost = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(extHost, {
      id: "ext-m3", label: "MacBook M3", standalone: true, transport: "agent", host_kind: "personal", owner: "admin",
      worker_up: true, error: null, platform: null, platform_kind: "none", lw: null, lease_end: null, borrow: null,
      series: null, series_omitted: true,
      caps: {...OV.hosts[0].caps, source: "standalone", link: "agent", home: ["local", "ext-m3"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      work_disk: {root: "/Users/admin/work", total: 500 * 1024 ** 3, free: 180 * 1024 ** 3, work_b: 40 * 1024 ** 3, warn_gb: 20, stop_gb: 10, dirs: [{u: "proj-a/runs", b: 20 * 1024 ** 3, p: "proj-a"}], reclaimable: [{u: "old-run", b: 5 * 1024 ** 3}]},
    });
    const colabHost = {
      id: "colab-a100-780", label: "Colab A100", ephemeral: true, kind: "colab", spec: "A100", accel: "A100", cu_rate: 11.77,
      instance_id: "inst-780", project: "proj-a", started_at: S.generated - 1800, worker_up: true, error: null,
      caps: {source: "ephemeral", link: "push", ops: ["stop"], runner: "external", home: ["ephemeral", "colab-a100-780"], disk_scan: "none", claim: false, lifetime: "ttl", deadline: true, billing: "hourly", platform_ops: "none", tenancy: "ephemeral", keepalive: "none", pool: null},
      status: {t: S.generated - 5, info: {gpus: [{i: 0, uuid: "GPU-A100", name: "NVIDIA A100", used: 12288, total: 40960, util: 88}], nproc: 12, cpu_quota: 12, cpu_used: 4.2, mem: {used: 18, limit: 83}}, running: [{name: "finetune-780", project: "proj-a", t0: S.generated - 600, gpus: ["GPU-A100"], use: {vram: 12288, cores: 4.0}}], external: [], waiting: []},
    };
    S.hosts.push(extHost, colabHost);
    let serHits = 0;
    const mkFx = (drive) => async u => {
      if (u === "api/host/ext-m3/series.json") {
        serHits++;
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({series: [
          {t: S.generated - 3600, mem: 12, anon: 8, lim: 32, cpu: 2.5, gpu: [[4096, 16384, 0, 50]]},
          {t: S.generated - 60, mem: 14, anon: 9, lim: 32, cpu: 3.1, gpu: [[6144, 16384, 0, 72]]},
        ]})};
      }
      if (u === "api/hosts") return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({hosts: [{id: "ext-m3", standalone: true, users: ["alice"]}]})};
      if (u === "api/me") return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({...ADMIN_ME, colab: {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive}})};
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({days: 7, total_gpu_hours: 3.2, total_cu: 37.6, unrated_hours: 0, jobs_done: 2, jobs_failed: 0, jobs_running: 1, total_hours: 3.2, daily: [{date: "2026-12-06", label: "12-06", gpu_hours: 3.2, cu: 37.6, unrated_hours: 0, jobs: 2}], specs: [{spec: "A100", hours: 3.2, gpu_hours: 3.2, cu: 37.6, unrated_hours: 0, jobs_done: 2, jobs_failed: 0, jobs_running: 1, online: 1, projects: []}]})};
      if (u.startsWith("fleet/")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({series: []})};
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => structuredClone(S)};
    };
    const lowDrive = {total_gb: 100, used_gb: 25, free_gb: 75, trash_gb: 0, at: S.generated - 60};
    const highDrive = {total_gb: 100, used_gb: 91, free_gb: 9, trash_gb: 1.5, at: S.generated - 60};
    const timers = [];
    const C = mkCtx(ctx.ovSrc, S, {hash: "#/hosts", filename: "overview.js", me: {...ADMIN_ME, colab: {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive: lowDrive}}, fetch: mkFx(lowDrive)});
    C.RR = RR;
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flushTimers = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };

    // 1. 全部 / 独立 / Colab / 侧边栏统一点击开主机抽屉，无冗余「详情」或「主机页」按钮
    const hAll = page(C, "#/hosts");
    has(hAll, 'data-go="#/host-drw/srv-a"');
    has(hAll, 'data-go="#/host-drw/ext-m3"');
    has(hAll, 'data-go="#/host-drw/colab-a100-780"');
    ok(!hAll.includes(">详情</button>"), "全部主机卡不应保留冗余「详情」按钮");
    ok(!hAll.includes(">主机页</a>"), "全部主机卡不应保留冗余「主机页」按钮");
    const hCus = page(C, "#/hosts/custom");
    has(hCus, 'data-go="#/host-drw/ext-m3"');
    ok(!hCus.includes(">详情</button>"), "独立主机卡不应保留冗余「详情」按钮");
    ok(!el(C, "side").innerHTML.includes('data-sec="host"'), "侧栏不再展开具体主机列表（#1377）");

    // 2. 顶栏可点击面包屑（宽屏 + 375px 窄屏均可用，删除静态 .crumb 与首页「调度 /」）
    page(C, "#/");
    const topHome = el(C, "top").innerHTML;
    ok(!topHome.includes('class="crumb"') && !topHome.includes("调度 /"), "总览顶栏不应残留静态「调度 /」面包屑");
    page(C, "#/hosts/custom");
    page(C, "#/host/ext-m3");
    const topExt = el(C, "top").innerHTML;
    has(topExt, 'class="bcrumbs"', "独立主机完整页应渲染可点击面包屑导航");
    has(topExt, 'href="#/hosts"', "面包屑应包含返回全部主机的链接");
    has(topExt, 'href="#/hosts/custom"', "从独立主机选项卡进入时面包屑应包含返回独立主机的链接");
    ok(!topExt.includes('class="crumb"'), "不得残留不可点击的静态 .crumb");
    page(C, "#/p/proj-a");
    has(el(C, "top").innerHTML, 'href="#/"', "项目页顶栏面包屑应可点击返回总览");
    ok(!ctx.ovHtml.includes(".dsk, .crumb { display: none; }"), "窄屏 CSS 不得再隐藏可点击返回面包屑");
    has(ctx.ovHtml, ".crumb-lnk.crumb-last", "窄屏 CSS 应保留最近一级可点击返回按钮");

    // 3. hostDrawer 功能增强：告警、续租/借用/平台互跳 DSTACK、dNav + stepDrw、非 SCM 曲线懒加载重绘、折叠 recCard
    page(C, "#/hosts");
    run(C, 'nav("#/host-drw/srv-a")');
    const drwA = el(C, "drwp").innerHTML;
    clean(drwA, "#780 srv-a 抽屉");
    has(drwA, 'data-dnav="-1"', "主机抽屉应带上一台/下一台切换按钮");
    has(drwA, 'data-fold="rec:host-drw"', "主机抽屉底部应复用默认折叠的 recCard 记录区");
    const drwAMenu = run(C, '(() => { POP = {k: "menu:host-more", id: "srv-a"}; const s = hostDrawer("srv-a"); POP = null; return s; })()');
    has(drwAMenu, 'data-drw="#/hosts/scm/srv/srv-a"', "SCM 主机抽屉「更多 ▾」应提供压栈跳转平台与运维抽屉的入口");
    has(drwAMenu, "平台与运维");
    ok(!/运行\s+\d+\s*·\s*运行\s+\d+/.test(drwA), "主机抽屉状态行不得重复拼接「运行 N · 运行 N」");
    // 从 hostDrawer 跳 srvDrawer 并借 DSTACK 返回
    run(C, 'nav("#/hosts/scm/srv/srv-a")');
    const srvA = el(C, "drwp").innerHTML;
    has(srvA, 'data-dback', "从主机抽屉进入平台抽屉应显示返回按钮");
    has(srvA, 'data-drw="#/host-drw/srv-a"', "平台抽屉 worker 节应支持压栈回主机抽屉");
    run(C, '(() => { const h = DSTACK.pop(); nav(h, false, {back: true}); })()');
    ok(run(C, 'DKEY === "host:srv-a"'), "点返回按钮应回到 host:srv-a 抽屉");
    // stepDrw(1) 应按 hostOrder 切到下一台主机而不是误落 peopleOrder
    run(C, "stepDrw(1)");
    ok(run(C, 'DKEY === "host:srv-b"'), "主机抽屉 stepDrw(1) 应切换到下一台主机 srv-b，实际：" + run(C, "DKEY"));
    has(run(C, '(() => { POP = {k: "menu:host-more", id: "srv-b"}; const s = hostDrawer("srv-b"); POP = null; return s; })()'), "借用与平台", "借用机抽屉「更多 ▾」应提供「借用与平台」跳转");
    // 非 SCM 独立机抽屉按需拉取 series.json 并触发重绘 + 展开折叠记录区
    timers.length = 0; serHits = 0; run(C, 'delete HSER["ext-m3"];');
    run(C, 'nav("#/host-drw/ext-m3")');
    await flushTimers();
    ok(serHits === 1, "打开无 SCM 的独立机抽屉应按需请求 1 次 series.json，实际：" + serHits);
    const drwExt = el(C, "drwp").innerHTML;
    has(drwExt, 'data-range="6"', "独立机抽屉应支持 6 小时 / 24 小时曲线切换");
    has(drwExt, 'class="spark"', "拉取 series.json 完成后应自动重绘迷你曲线");
    has(drwExt, "1 处可回收", "独立机抽屉盘行应展示可回收目录提示");
    // 借普通用户验证脱敏：无 worker 日志、无平台跳转、无公共机 users
    const SU = JSON.parse(JSON.stringify(S));
    SU.fleet = null;
    SU.hosts = [extHost];
    const U = mkCtx(ctx.ovSrc, SU, {hash: "#/hosts", filename: "overview.js", me: {name: "alice", role: "user", account: true, admin: false, write: true, hosts: ["ext-m3"], scopes: ["read", "project"]}});
    U.RR = RR;
    run(U, 'nav("#/host-drw/ext-m3")');
    const drwU = el(U, "drwp").innerHTML;
    ok(!drwU.includes("worker 日志"), "普通用户在主机抽屉折叠记录里不得看到 worker 日志");
    ok(!drwU.includes("平台与运维"), "无 SCM 权限的普通用户不应看到平台与运维按钮");
    run(C, "closeDrw()");

    // 4. Colab 一级页结构：54:46 双栏 .pool-ws-grid（左栏资源框内置紧凑 CU/Drive 行）-> 在线实例 .colab-racks-sec 干净收尾
    const S_LOW = JSON.parse(JSON.stringify(S));
    S_LOW.my_colab = {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive: lowDrive};
    const CL = mkCtx(ctx.ovSrc, S_LOW, {hash: "#/colab", filename: "overview.js", me: {...ADMIN_ME, colab: S_LOW.my_colab}, fetch: mkFx(lowDrive)});
    CL.RR = RR;
    page(CL, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const colabLow = el(CL, "view").innerHTML;
    clean(colabLow, "#780/#1173 Colab 一级页（低水位 Drive）");
    has(colabLow, 'class="pool-ws-grid"', "Colab 页应复用 54:46 双栏网格 .pool-ws-grid");
    ok(!colabLow.includes(">主机页</a>"), "Colab 卡片不应再渲染冗余「主机页」按钮");
    const iGrid = colabLow.indexOf("pool-ws-grid");
    const iDrive = colabLow.indexOf("data-colab-drive-row=");
    const iInst = colabLow.indexOf("colab-racks-sec");
    ok(iGrid > 0 && iDrive > iGrid && iInst > iDrive, `Colab 区块主次顺序应为 双栏态势(${iGrid}) < 资源框 Drive 行(${iDrive}) < 在线实例(${iInst})`);
    ok(!colabLow.includes("colab-drive-strip"), "主卡底部不应再渲染独立 Google Drive 横条");
    ok(!colabLow.includes("colab-cu-fold") && !colabLow.includes("colab-events-fold"), "主卡底部不应再渲染 CU 或池事件折叠条");
    has(colabLow, 'data-drw="#/colab/drive/', "Colab 资源框 Drive 行应打开 #/colab/drive 侧滑抽屉");
    has(colabLow, 'href="#/colab/drive/', "Colab 资源框 Drive 行应与 CU 行同款带 href 与 data-drw");
    // 高水位时 Google Drive 紧凑行标出预警色徽标
    const S_HI = JSON.parse(JSON.stringify(S));
    S_HI.my_colab = {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive: highDrive};
    const CH = mkCtx(ctx.ovSrc, S_HI, {hash: "#/colab", filename: "overview.js", me: {...ADMIN_ME, colab: S_HI.my_colab}, fetch: mkFx(highDrive)});
    CH.RR = RR;
    page(CH, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const colabHigh = el(CH, "view").innerHTML;
    has(colabHigh, "colab-drive-row is-low", "高水位时 Colab 资源框 Drive 行应标预警态");
    has(colabHigh, "b-warn", "高水位时 Google Drive 占比徽标应标预警色");
    // 0 台在线 Colab 时干净提示未占用池内名额
    const S0 = JSON.parse(JSON.stringify(S_LOW));
    S0.hosts = S0.hosts.filter(h => !h.ephemeral);
    const C0 = mkCtx(ctx.ovSrc, S0, {hash: "#/colab", filename: "overview.js", me: {...ADMIN_ME, colab: S0.my_colab}, fetch: mkFx(lowDrive)});
    C0.RR = RR;
    page(C0, "#/colab");
    has(el(C0, "view").innerHTML, "未占用池内名额", "0 台在线 Colab 实例应提示未占用池内名额");
  });

  t("overview", "#889 PR3 多卡主机页 gpuSegs 防均分预留、resCard 留卡/保活徽标与 hostDrawer 逐卡紧凑明细（含普通用户脱敏）", () => {
    const {OVMG, OVMGU, accCtx, ADMIN_ME, OWNER_ME} = ctx;
    const A = accCtx(OVMG, ADMIN_ME, "#/host/gpu4-a");
    const hp = page(A, "#/host/gpu4-a");
    clean(hp, "#889 4 卡异构主机页");
    has(hp, "排空留卡", "GPU 3 留卡排空应在资源卡展示排空留卡徽标");
    has(hp, "保活", "GPU 2 空闲保活应在资源卡展示保活徽标");
    // 回归：gpuSegs 多卡预留计算不得按卡数盲目均分总 acct.vram
    const segRes = run(A, `(() => {
      const h = {
        id: "t-mg",
        status: {
          info: {gpus: [
            {i: 0, uuid: "G0", used: 22528, total: 40960, util: 90},
            {i: 1, uuid: "G1", used: 14336, total: 40960, util: 60},
            {i: 2, uuid: "G2", used: 12288, total: 40960, util: 50},
          ]},
          running: [{
            project: "proj-a", name: "mp3_asym", gpus: ["G0", "G1", "G2"],
            est: {vram: 16},
            acct: {vram: 61440},
            use: {vram: 49152, vram_by: {"G0": 22528, "G1": 14336, "G2": 12288}},
          }],
          external: [], gpu_procs: [], room: {gpus: {}},
        },
      };
      return [0, 1, 2].map(idx => {
        const g = h.status.info.gpus[idx];
        const r = gpuSegs(h, g);
        return {idx, mark: r.mark};
      });
    })()`);
    ok(!segRes[0].mark, "GPU 0 实测 22G ≥ 单卡估计 16G，不应按 acct/3=20G 误画预留竖标：" + JSON.stringify(segRes[0]));
    ok(segRes[1].mark && segRes[1].mark.includes("16.0 / 40.0 GiB") && segRes[1].mark.includes("含预留 2.0 GiB"), "GPU 1 实测 14G < 单卡估计 16G，应按每卡 16.0 GiB 标预留：" + JSON.stringify(segRes[1]));
    ok(segRes[2].mark && segRes[2].mark.includes("16.0 / 40.0 GiB") && segRes[2].mark.includes("含预留 4.0 GiB"), "GPU 2 实测 12G < 单卡估计 16G，应按每卡 16.0 GiB 标预留：" + JSON.stringify(segRes[2]));
    // hostDrawer 逐卡紧凑明细行 + 异构卡型汇总
    const dAdmin = drw(A, "#/host-drw/gpu4-a");
    clean(dAdmin, "#889 管理员 4 卡异构主机抽屉");
    has(dAdmin, "2×A100 + 2×L40", "主机抽屉应展示异构卡型 2×A100 + 2×L40");
    has(dAdmin, 'class="hc-card-list"', "多卡主机抽屉应渲染逐卡紧凑明细列表 .hc-card-list");
    has(dAdmin, 'class="hc-card-row"', "多卡主机抽屉应渲染逐卡明细行 .hc-card-row");
    has(dAdmin, "排空留卡", "主机抽屉 GPU 3 应标排空留卡");
    has(dAdmin, "保活", "主机抽屉 GPU 2 应标保活");
    // 普通用户打开同一 4 卡机抽屉：保留脱敏排空留卡，绝不泄名
    const U = accCtx(OVMGU, {...OWNER_ME, hosts: ["gpu4-a", "gpu1-b", "gpu1-c", "gpu8-d"], pools: ["pool:mix", "pool:maint"], pool_member: true}, "#/hosts");
    const dUser = drw(U, "#/host-drw/gpu4-a");
    clean(dUser, "#889 普通用户 4 卡异构主机抽屉");
    has(dUser, "2×A100 + 2×L40", "普通用户主机抽屉保留异构卡型");
    has(dUser, "排空留卡", "普通用户主机抽屉应展示脱敏排空留卡态");
    has(tips(dUser), "为 4 卡独占任务排空留卡", "普通用户悬停应显示脱敏留卡原因");
    ok(!dUser.includes("bob_mp4_excl") && !dUser.includes("sec_repo") && !dUser.includes("proj-b"),
      "普通用户主机抽屉严禁泄露他人项目名、任务名或路径");
    // 熔断清盘回归：主机抽屉 hostNowSec 对 excl="host" 与 room.unacct 均排除空闲可调度态
    const xhDrw = run(A, `(() => {
      const h = {
        id: "h-xh-drw", label: "4卡机", worker_up: true,
        status: {
          info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "XD-" + i, name: "NVIDIA A100", used: 0, total: 40960, util: 0}))},
          running: [{project: "proj-a", name: "xhost_one", gpus: ["XD-0"], excl: "host", hold: false}],
          external: [], gpu_procs: [], room: {owner: [], unacct: []},
        },
      };
      return hostNowSec(h);
    })()`);
    has(xhDrw, "整机独占", "主机抽屉未绑卡行应标整机独占");
    ok(!xhDrw.includes("空闲可调度"), "整机独占期间主机抽屉绝不可出现空闲可调度");
  });
  ta("overview", "#901 主机详情抽屉（hostDrawer）的「撤回常驻」直达入口、权限边界与撤回后跳转", async () => {
    const mkSnap = ({pool = null, hostPool = null, running = [], waiting = []} = {}) => {
      const S = JSON.parse(JSON.stringify(OV));
      S.pool = pool;
      S.regs = [];
      S.fleet.servers = [...(S.fleet.servers || []).filter(x => x.id !== "srv-hosted"), {
        id: "srv-hosted", holder: "PERSON2", job: "PERSON2", label: "srv-hosted", ssh: "root@10.0.0.91", port: 15091,
        pool: "pool-public", public: true, state: "idle", last: S.generated - 30, started: S.generated - 3600,
        lease_end: S.generated + 86400 * 3, sample: {state: "idle", gpus: [{i: 0, name: "RTX 4090", used: 0, total: 24576, util: 0}], work: []},
        guard: {status: "worker", on: false},
        manage: {on: false, auto: false, opt_out: false, hosted: true, account: "bob", can_toggle: false, worker_up: true, state: "hosted", blocked: false, why: "已在主机清单 [[hosts]] 单独配置"},
      }];
      S.hosts = [...(S.hosts || []).filter(x => x.id !== "srv-hosted"), {
        id: "srv-hosted", label: "91（PERSON2）", worker_up: true, error: null, log: [], done: [],
        pool_id: hostPool ? hostPool.id : null, pool_label: hostPool ? hostPool.label : null,
        caps: {source: "config", tenancy: "shared", link: "ssh", home: ["shared", "/data/me/labmon"]},
        status: {t: S.generated - 10, info: {gpus: [{i: 0, uuid: "GPU-H", name: "RTX 4090", used: 0, total: 24576, util: 0}]}, running, waiting, external: []},
      }];
      return S;
    };

    // 1. 内网管理员 + 空池空闲：hostDrawer 展示可点「撤回常驻」按钮，确认后 POST api/fleet/demote；刷新后主机从 D.hosts 移除时平滑切往 srvDrawer 并保留成功回执
    const SFree = mkSnap({pool: null});
    const A = accCtx(SFree, ADMIN_ME, "#/hosts");
    run(A, `POSTED = []; collectNow = async () => { D.hosts = D.hosts.filter(h => h.id !== "srv-hosted"); render(false); };`);
    A.fetch = (u, o) => {
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({id: "srv-hosted", msg: "已撤回 srv-hosted 的常驻主机登记"})});
    };
    const hFree = drw(A, "#/host-drw/srv-hosted");
    clean(hFree, "#901 hostDrawer 可撤回常驻");
    const hFreeMenu = run(A, '(() => { POP = {k: "menu:host-more", id: "srv-hosted"}; const s = hostDrawer("srv-hosted"); POP = null; return s; })()');
    has(hFreeMenu, 'data-dem="ask" data-id="srv-hosted" data-where="host"');
    // 非源自组内的普通主机不展示撤回常驻按钮
    const hPlain = run(A, '(() => { POP = {k: "menu:host-more", id: "srv-a"}; const s = hostDrawer("srv-a"); POP = null; return s; })()');
    ok(!hPlain.includes("撤回常驻"), "非源自组内的自用主机不应展示撤回常驻");
    // 回到 srv-hosted 触发二次确认与提交
    drw(A, "#/host-drw/srv-hosted");
    run(A, `fleetDemoteAct("ask", {id: "srv-hosted", where: "host"})`);
    has(el(A, "drwp").innerHTML, 'data-dem="go" data-id="srv-hosted" data-where="host"');
    await run(A, `fleetDemoteAct("go", {id: "srv-hosted", where: "host"})`);
    const demReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/demote')");
    ok(demReq && demReq[1]?.id === "srv-hosted", "hostDrawer 应提交 POST api/fleet/demote");
    ok(A.location.hash === "#/hosts/scm/srv/srv-hosted", "撤回后主机不在 D.hosts 时应平滑切到 srvDrawer：" + A.location.hash);
    ok(!run(A, "DSTACK").includes("#/host-drw/srv-hosted"), "撤回后切往 srvDrawer 时不得把已移除的 hostDrawer 死链留在 DSTACK");
    has(el(A, "drwp").innerHTML, "已撤回 srv-hosted 的常驻主机登记", "切到 srvDrawer 后应保留成功回执");

    // 2. 内网管理员 + 仍在算力池中：置灰按钮 + 编辑算力池直达入口 + 移动端可见文字原因
    const SPool = mkSnap({
      pool: {pools: [{id: "a100", label: "A100 池", hosts: [{id: "srv-hosted"}]}]},
      hostPool: {id: "a100", label: "A100 池"},
    });
    const CP = accCtx(SPool, ADMIN_ME, "#/hosts");
    const hPool = drw(CP, "#/host-drw/srv-hosted");
    clean(hPool, "#901 hostDrawer 仍在算力池中");
    const hPoolMenu = run(CP, '(() => { POP = {k: "menu:host-more", id: "srv-hosted"}; const s = hostDrawer("srv-hosted"); POP = null; return s; })()');
    ok(!hPoolMenu.includes('data-dem="ask"'));
    has(hPoolMenu, 'data-drw="#/pool/edit/a100"', "hostDrawer 仍在池中「更多 ▾」应附编辑算力池直达入口");
    has(hPool, "仍在算力池「A100 池」中，请先移出算力池后再撤回常驻");

    // 3. 内网管理员 + 有在跑任务：置灰并给出明文原因
    const SRun = mkSnap({running: [{name: "j1"}]});
    const hRun = drw(accCtx(SRun, ADMIN_ME, "#/hosts"), "#/host-drw/srv-hosted");
    ok(!hRun.includes('data-dem="ask"'));
    has(hRun, "主机上仍有 1 个在跑 任务，暂不可撤回常驻");

    // 4. 公网管理员：置灰并提示仅内网可操作
    const PUB = accCtx(SFree, {...ADMIN_ME, entry: "public", ops: true}, "#/hosts");
    const hPub = drw(PUB, "#/host-drw/srv-hosted");
    ok(!hPub.includes('data-dem="ask"'));
    has(hPub, "仅内网管理员入口可撤回常驻登记");

    // 5. 普通用户：绝不展示撤回常驻按钮或提示
    const U = accCtx(SFree, {...OWNER_ME, admin: false, hosts: ["srv-hosted"]}, "#/hosts");
    const hUser = drw(U, "#/host-drw/srv-hosted");
    clean(hUser, "#901 普通用户 hostDrawer");
    ok(!hUser.includes("撤回常驻") && !hUser.includes("data-dem"), "普通用户 hostDrawer 绝不可见撤回常驻");
  });
};

function makeHostSharingSetup(ctx) {
  const {OV, NOW} = ctx;
  return () => {
    const S = JSON.parse(JSON.stringify(OV));
    const baseH = JSON.parse(JSON.stringify(OV.hosts[0]));
    const pubH = {...baseH, id: "pub-fix", label: "公共机", standalone: true, transport: "agent", platform_kind: "none",
      owner: null, host_kind: "public", shared_count: 0, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "pub-fix"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    const privH = {...baseH, id: "bob-priv", label: "Bob私有", standalone: true, transport: "agent", platform_kind: "none",
      owner: "bob", host_kind: "personal", shared_count: 0, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "bob-priv"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    const shH = {...baseH, id: "bob-sh", label: "Bob共享", standalone: true, transport: "agent", platform_kind: "none",
      owner: "bob", host_kind: "owner_shared", shared_count: 2, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "bob-sh"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "owner_shared", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人·共享", tip: "个人共享主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    // 机主优先排位解释（rankTip owner_prio）
    shH.status = {
      ...shH.status,
      waiting: [
        {project: "proj-a", name: "own_w1", since: NOW - 60, why: "显存不够", pos: {n: 1, puse: 8.0, owner_prio: true, focus: false, ratio: 8.0}},
        {project: "proj-b", name: "guest_w1", since: NOW - 300, why: "显存不够", pos: {n: 2, puse: 0.2, focus: false, ratio: 0.2}},
      ],
    };
    S.hosts = [pubH, privH, shH];
    S.avatars = {users: {alice: "v1"}, people: {}};
    const cands = [
      {name: "alice", person: "爱丽丝", avatar_v: "v1"},
      {name: "bob", person: "鲍勃", avatar_v: null},
      {name: "boss", person: "管理员", avatar_v: null},
      {name: "carol", person: "卡罗尔", avatar_v: null},
    ];
    const reqLog = [];
    const mkFetch = (apiHosts) => async (u, o = {}) => {
      const m = o.method || "GET";
      const body = o.body ? JSON.parse(o.body) : null;
      reqLog.push([m, u, body]);
      if (u === "api/hosts/external/candidates") return {ok: true, status: 200, json: async () => ({candidates: cands})};
      if (u === "api/hosts") return {ok: true, status: 200, json: async () => ({hosts: apiHosts})};
      if (u.startsWith("api/hosts/external/") && m === "PATCH") {
        const usersOut = ["bob", ...(body?.users || [])];
        return {ok: true, status: 200, json: async () => ({
          host: {id: "bob-sh", label: "Bob共享", transport: "agent", owner: "bob", users: usersOut, host_kind: usersOut.length > 1 ? "owner_shared" : "personal", shared_count: usersOut.length - 1},
          msg: body?.force_stop_revoked ? "已撤回 alice 的共享并向 1 个在跑任务发送受控终止请求" : "已撤回 alice 的共享（温和收尾）",
        })};
      }
      if (u.startsWith("api/hosts/external/bob-sh/token")) return {ok: true, status: 200, json: async () => ({token_info: {prefix: "lma_test"}, agent_guide: {}})};
      if (u.startsWith("collect?")) return {ok: true, status: 202, json: async () => ({state: "done"})};
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(S)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };

    return {S, pubH, shH, reqLog, mkFetch};
  };
}

function registerHostSharing(ctx, setup) {
  const {ok, ta, clean, has, ADMIN_ME, USER_ME, RR, mkCtx, run, el, page, drw} = ctx;
  ta("overview", "#481 PR2 独立主机四态徽章、可视化带头像选人 UI、被共享管理员零管理权与撤回共享确认框", async () => {
    const {S, pubH, shH, reqLog, mkFetch} = setup();
    // 1. 机主（bob）视角：看到「实验室公共机」「个人私有」「已共享 2 人」，并看到快捷「共享给…」入口
    const bobMe = {...USER_ME, name: "bob", write: true, hosts: ["pub-fix", "bob-priv", "bob-sh"]};
    const bobApiHosts = [
      {id: "pub-fix", standalone: true, transport: "agent", owner: null, host_kind: "public", shared_count: 0},
      {id: "bob-priv", standalone: true, transport: "agent", owner: "bob", host_kind: "personal", shared_count: 0, users: ["bob"]},
      {id: "bob-sh", standalone: true, transport: "agent", owner: "bob", host_kind: "owner_shared", shared_count: 2, users: ["bob", "alice", "boss"],
       user_activity: {alice: {running: 1, queued: 1, queues: 1}, boss: {running: 0, queued: 2, queues: 1}}},
    ];
    const B = mkCtx(ctx.ovSrc, S, {hash: "#/", filename: "overview.js", me: bobMe, fetch: mkFetch(bobApiHosts)});
    B.RR = RR;
    const bobHome = page(B, "#/");
    clean(bobHome, "#481 机主总览统一标签");
    has(bobHome, ">本机盘</span>");
    has(bobHome, ">个人</span>");
    has(bobHome, ">个人·共享</span>");
    // rankTip 解释机主非抢占优先
    const rTip1 = run(B, '(() => { const h = D.hosts[2], ws = h.status.waiting.map(w => ({...w, h})); return rankTip(ws[0], ws); })()');
    const rTip2 = run(B, '(() => { const h = D.hosts[2], ws = h.status.waiting.map(w => ({...w, h})); return rankTip(ws[1], ws); })()');
    has(rTip1, "机主优先：个人共享机上有空资源时机主本人项目非抢占优先放行");
    has(rTip2, "属于本机机主，个人共享机有空资源时机主优先放行");

    // 2. 被共享管理员（boss）视角：总览主机墙看到统一标签，且对他人共享机 bob-sh 绝无编辑/共享/启停按钮
    const bossMe = {...ADMIN_ME, name: "boss", scopes: ["read", "project", "admin", "deploy"]};
    const SAdm = JSON.parse(JSON.stringify(S));
    SAdm.hosts = [pubH, shH];
    const A = mkCtx(ctx.ovSrc, SAdm, {hash: "#/", filename: "overview.js", me: bossMe, fetch: mkFetch([
      {id: "pub-fix", standalone: true, transport: "agent", owner: null, host_kind: "public", shared_count: 0, users: ["alice"]},
      {id: "bob-sh", standalone: true, transport: "agent", owner: "bob", host_kind: "owner_shared", shared_count: 2},
    ])});
    A.RR = RR;
    page(A, "#/hosts");
    await new Promise(r => setTimeout(r, 10));
    const admStand = el(A, "view").innerHTML;
    clean(admStand, "#481 被共享管理员主机页");
    has(admStand, ">本机盘</span>");
    has(admStand, ">个人·共享</span>");
    ok(!admStand.includes('data-drw="#/ext/pub-fix"') && !admStand.includes('data-swk="open-stop"'), "主机卡片墙不再平铺编辑/共享/停 worker 按钮");
    const pubDrw = drw(A, "#/host-drw/pub-fix");
    has(pubDrw, 'data-drw="#/ext/pub-fix"', "管理员在抽屉内可编辑实验室公共机");
    const bobDrw = drw(A, "#/host-drw/bob-sh");
    const bobMenu = run(A, '(() => { POP = {k: "menu:host-more", id: "bob-sh"}; const s = hostDrawer("bob-sh"); POP = null; return s; })()');
    ok(!bobDrw.includes('data-drw="#/ext/bob-sh"') && !bobDrw.includes('data-drw="#/ext/share/bob-sh"'), "被共享管理员对他人共享机绝不能显示编辑或共享按钮");
    ok(!bobMenu.includes('data-swk="open-stop" data-id="bob-sh"'), "被共享管理员对他人共享机绝不能显示停止 worker 按钮");
    // 管理员新增外部机抽屉：展示公共/私有二选一分段开关 + 带头像选人芯片，彻底无手输文本框
    page(A, "#/ext/new");
    await new Promise(r => setTimeout(r, 10));
    const admNew = el(A, "drwp").innerHTML;
    clean(admNew, "#481 管理员新增外部机抽屉");
    has(admNew, 'data-extseg="host_mode" data-val="public"');
    has(admNew, 'data-extseg="host_mode" data-val="personal"');
    has(admNew, "实验室公共固定机");
    has(admNew, "个人私有主机");
    has(admNew, "算力池 → 共享主机");
    ok(!/data-extseg="user_scope"|成员调度权重/.test(admNew));
    ok(!admNew.includes('data-extf="owner"') && !admNew.includes('data-extf="users"'), "彻底删除手输 owner/users 文本框");
    // 切到个人私有主机模式：出现单选机主芯片选择器，多选共享芯片自动排除所选机主
    run(A, 'extSegAct("host_mode", "personal")');
    const admPers = el(A, "drwp").innerHTML;
    has(admPers, 'data-upick="owner"');
    has(admPers, "api/avatar/alice?v=v1");
    ok(!admPers.includes('data-upick="users" data-upick-mode="multi" data-u="boss"'), "个人私有模式下共享芯片应排除当前机主 boss");

    // 3. 机主（bob）打开快捷共享抽屉 #/ext/share/bob-sh：自动排除 bob 自己，取消勾选有在跑任务的 alice 弹出撤回确认框并支持可选强停
    reqLog.length = 0;
    page(B, "#/ext/share/bob-sh");
    await new Promise(r => setTimeout(r, 10));
    const shDrw = el(B, "drwp").innerHTML;
    clean(shDrw, "#481 快捷共享抽屉");
    has(shDrw, "共享主机 · bob-sh");
    has(shDrw, 'data-upick="users" data-upick-mode="multi" data-u="alice"');
    has(shDrw, 'data-upick="users" data-upick-mode="multi" data-u="boss"');
    ok(!shDrw.includes('data-upick="users" data-upick-mode="multi" data-u="bob"'), "机主自身不应出现在共享多选芯片中");
    // 取消勾选 alice（在跑 1 个，待跑 1 个）并点保存 → 弹出撤回确认框（含强停勾选框），暂不发 PATCH
    run(B, 'userPickerToggle("users", "alice", "multi"); extAct("save")');
    const revHtml = el(B, "drwp").innerHTML;
    clean(revHtml, "#481 撤回共享确认框（有在跑）");
    has(revHtml, "确认撤回 alice 的共享授权？");
    has(revHtml, 'data-extf="forceStopRevoked"', "被撤回者有在跑任务时应展示强停勾选框");
    ok(!reqLog.some(([m]) => m === "PATCH"), "未确认前不应发出 PATCH 请求");
    // 勾选强停并确认保存 → 发出 PATCH 并携带 force_stop_revoked: true
    run(B, 'extInput({dataset: {extf: "forceStopRevoked"}, type: "checkbox", checked: true}, "change")');
    await run(B, 'extAct("save-confirm")');
    const patchCall = reqLog.find(([m, u]) => m === "PATCH" && u === "api/hosts/external/bob-sh");
    ok(!!patchCall, "确认撤回后应发送 PATCH api/hosts/external/bob-sh");
    ok(patchCall[2]?.force_stop_revoked === true, "勾选强停后应传 force_stop_revoked: true");
    ok(JSON.stringify(patchCall[2]?.users) === '["boss"]', "保留未撤回的 boss：" + JSON.stringify(patchCall[2]?.users));
    // 仅撤回只有待跑队列没有在跑任务的 boss → 弹出确认框但不展示强停勾选框
    reqLog.length = 0;
    run(B, 'userPickerToggle("users", "boss", "multi"); extAct("save")');
    const revQueueOnly = el(B, "drwp").innerHTML;
    has(revQueueOnly, "确认撤回 boss 的共享授权？");
    ok(!revQueueOnly.includes('data-extf="forceStopRevoked"'), "被撤回者无在跑任务时不应显示强停勾选框");
    await run(B, 'extAct("save-confirm")');
    const patchCall2 = reqLog.find(([m, u]) => m === "PATCH" && u === "api/hosts/external/bob-sh");
    ok(!!patchCall2 && !patchCall2[2]?.force_stop_revoked, "温和收尾确认不应传 force_stop_revoked");

    // 4. Codex 审查回归（P2）：候选账号接口返回 503 时必须停止自动重发（不因 render(false) 死循环），仅点击「重试」时再发
    let failCandHits = 0;
    const failFetch = async url => {
      if (url === "api/hosts/external/candidates") {
        failCandHits++;
        return {ok: false, status: 503, json: async () => ({error: "服务暂时不可用"})};
      }
      return {ok: true, status: 200, json: async () => ({hosts: []})};
    };
    const F = mkCtx(ctx.ovSrc, SAdm, {hash: "#/ext/new", filename: "overview.js", me: bossMe, fetch: failFetch});
    F.RR = RR;
    page(F, "#/ext/new");
    run(F, 'extSegAct("host_mode", "personal")');
    await new Promise(r => setTimeout(r, 30));
    ok(failCandHits === 1, "候选账号接口 503 失败后不应在渲染中循环重试，实际请求次数：" + failCandHits);
    has(el(F, "drwp").innerHTML, "加载成员列表失败");
    has(el(F, "drwp").innerHTML, 'data-upick-act="reload"');
    // 手动点击重试按钮才再次请求
    await run(F, 'userPickerAct("reload", "users")');
    await new Promise(r => setTimeout(r, 15));
    ok(failCandHits === 2, "用户点击重试按钮应触发第 2 次请求，实际：" + failCandHits);
  });
}

function registerRenewAlertTier(ctx) {
  const {ok, t, ta, clean, has, OV, OVU, ADMIN_ME, USER_ME, OWNER_ME, RR, accCtx, mkCtx, el, NOW, H, run, drw, page} = ctx;

  t("overview", "#1152 优雅续租提示双视角分层降噪：普通用户池机静默 + 本人外租/自管机保留提醒", () => {
    const end = NOW + 5 * H;
    const mkHost = (id, label, extra = {}) => ({
      id, label, worker_up: true, lease_end: end,
      status: {info: {gpus: [{i: 0, uuid: "g0", used: 0, total: 16384, util: 0}], mem: {used: 2, anon: 1, limit: 32}}, running: [], waiting: [], overrides: []},
      ...extra,
    });
    const S = JSON.parse(JSON.stringify(OVU));
    S.projects = [S.projects[0]];
    S.projects[0].alerts = 0; S.projects[0].alert_msgs = [];
    S.disk = {df: {total: 100, free: 80}, alerts: []};
    S.fleet = null;
    S.hosts = [
      mkHost("pool-dl", "池控流机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}, renew: {stage: "deadline", mode: "deadline", state: "waiting", auto: true, deadline: end - 7200, end, why: "软截止控流"}}),
      mkHost("pool-dr", "池排空机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}, renew: {stage: "draining", mode: "drain", state: "waiting", auto: true, deadline: end - 7200, end, why: "排空中"}}),
      mkHost("pool-gs", "池优雅停机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}, renew: {stage: "grace_stop", mode: "drain", state: "waiting", auto: true, why: "优雅停等待中"}}),
      mkHost("pool-rd", "池已排空机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}, renew: {stage: "ready", state: "ready", auto: true, why: "已排空"}}),
      mkHost("pool-rn", "池续租中机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}, renew: {stage: "renewing", state: "waiting", auto: true, why: "自动续租中"}}),
      mkHost("pool-soon", "池临期机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub"}}),
    ];
    const UME = {...USER_ME, name: "amy", own: ["proj-a"], hosts: [], pools: ["pool:p1"]};
    const CU = accCtx(S, UME, "#/");
    const hHome = page(CU, "#/");
    clean(hHome, "#1152 普通用户池机优雅续租总览");
    for (const h of S.hosts) {
      ok(run(CU, `alertsOf(D.hosts.find(x => x.id === "${h.id}")).length`) === 0, `普通用户池机 ${h.id} 不应进 alertsOf 红警`);
    }
    ok(run(CU, "homeKpiAlertData(true).na") === 0, "普通用户仅有池机优雅续租时「我的告警」计数必须为 0");
    ok(!hHome.includes("请到平台手动续租（未配置组内服务器管理）"), "普通用户绝不能出现未配置组内服务器管理错拼文案");
    ok(!hHome.includes('id="home-alerts"'), "普通用户无真实告警时总览不渲染红色告警栏");
    ok(run(CU, 'hostDot(D.hosts.find(x => x.id === "pool-dl"))') === "var(--ok)", "池机软截止控流不应把普通用户主机点拉黄");
    ok(run(CU, 'hostDot(D.hosts.find(x => x.id === "pool-rd"))') === "var(--ok)", "池机 ready 不应把普通用户主机点拉黄");
    ok(run(CU, 'hostDot(D.hosts.find(x => x.id === "pool-soon"))') === "var(--ok)", "池机临期不应把普通用户主机点拉黄");
    has(run(CU, 'renewChip(D.hosts.find(x => x.id === "pool-dl"))'), "软截止控流", "主机卡仍保留温和 renewChip");
    has(run(CU, 'renewChip(D.hosts.find(x => x.id === "pool-dr"))'), "排空中等待在跑完", "主机卡仍保留排空温和徽章");

    // 本人自管外租机与本人自管非池 SCM 机保留提醒，且不误导去点管理员按钮或暴露 fops
    const S2 = JSON.parse(JSON.stringify(S));
    S2.hosts.push(
      mkHost("own-ext", "我的外租机", {standalone: true, host_kind: "personal", owner: "amy", platform_kind: "other"}),
      mkHost("own-scm", "我的自管机", {host_kind: "member", owner: "amy", platform: {pool: "priv"}}),
      mkHost("own-scm-rd", "我的可续机", {host_kind: "member", owner: "amy", platform: {pool: "priv"}, renew: {state: "ready", why: "都跑完了"}}),
    );
    const CU2 = accCtx(S2, {...UME, hosts: ["own-ext", "own-scm", "own-scm-rd"]}, "#/");
    const alExt = run(CU2, 'alertsOf(D.hosts.find(x => x.id === "own-ext")).map(a => a.msg)').join("\n");
    has(alExt, "请在外平台手动续租或提前迁移任务", "普通用户本人外租机临期应保留外平台续租提醒");
    const alScm = run(CU2, 'alertsOf(D.hosts.find(x => x.id === "own-scm")).map(a => a.msg)').join("\n");
    has(alScm, "到期", "普通用户本人非池 SCM 机临期应保留提醒");
    ok(!alScm.includes("到主机页点「预备续租」") && !alScm.includes("未配置组内服务器管理"), "普通用户无平台操作权时不应提示点预备续租：" + alScm);
    const alScmRd = run(CU2, 'alertsOf(D.hosts.find(x => x.id === "own-scm-rd")).map(a => a.msg)').join("\n");
    has(alScmRd, "可以续租了", "普通用户本人非池 SCM 机 ready 应保留提醒");
    ok(!alScmRd.includes("到主机页点「续租」") && !alScmRd.includes("未配置组内服务器管理"), "普通用户无平台操作权时不应提示到主机页点续租：" + alScmRd);
  });

  t("overview", "#1152 管理员自动续租分层降噪与组内服务器 fleetAlerts/fDot 同口径", () => {
    const end = NOW + 5 * H;
    const S = JSON.parse(JSON.stringify(OV));
    S.projects = [S.projects[0]];
    S.projects[0].alerts = 0; S.projects[0].alert_msgs = [];
    S.disk = {df: {total: 100, free: 80}, alerts: []};
    S.fleet.ops.platform.issues = [];
    S.fleet.quota.public = 1; S.fleet.quota.public_max = 4;
    const baseH = JSON.parse(JSON.stringify(S.hosts[0]));
    const mkHost = (id, label, extra = {}) => ({
      ...JSON.parse(JSON.stringify(baseH)),
      id, label, worker_up: true, lease_end: end, error: null, status_error: null,
      health: {state: "up"}, borrow: null, renew: null,
      status: {...baseH.status, running: [], waiting: [], overrides: [], throttle: null, kafight: null, keepalive: {}},
      ...extra,
    });
    const mkSrv = (id, holder, extra = {}) => ({
      id, holder, pool: "pool-public", public: true, state: "keepalive", down: null, error: null,
      lease_end: end, guard: {on: true, status: "ok"}, sample: null, ...extra,
    });
    S.hosts = [
      mkHost("h-auto-ok", "池自动正常", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public"}, renew: {stage: "ready", state: "ready", auto: true, why: "已排空"}}),
      mkHost("h-auto-dl", "池控流正常", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public"}, renew: {stage: "deadline", mode: "deadline", state: "waiting", auto: true, why: "软截止控流"}}),
      mkHost("h-manual", "未开自动机", {pool_id: null, platform: {pool: "pool-private"}}),
      mkHost("h-skip", "本期不续机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public"}}),
      mkHost("h-blk", "自动受阻机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public"}}),
      mkHost("h-held", "待放行机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public"}, renew: {state: "held", why: "有 1 格不可自愈本地文件"}}),
      mkHost("h-other", "外租机", {standalone: true, platform: null, platform_kind: "other"}),
      mkHost("gpu-pool-1", "异ID升格机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pool-public", fleet_id: "srv-alias"}}),
    ];
    S.fleet.mine = [
      mkSrv("h-manual", "ME", {mine: true, pool: "pool-private", public: false}),
    ];
    S.fleet.servers = [
      mkSrv("h-auto-ok", "POOL1", {promoted: true, host_id: "h-auto-ok", manage: {hosted: true}}),
      mkSrv("h-auto-dl", "POOL2", {promoted: true, host_id: "h-auto-dl", manage: {hosted: true}}),
      mkSrv("h-skip", "POOL3", {promoted: true, host_id: "h-skip", manage: {hosted: true}}),
      mkSrv("h-blk", "POOL4", {promoted: true, host_id: "h-blk", manage: {hosted: true}}),
      mkSrv("h-held", "POOL5", {promoted: true, host_id: "h-held", manage: {hosted: true}}),
      mkSrv("srv-alias", "POOL6", {promoted: true, host_id: "gpu-pool-1", manage: {hosted: true}}),
      mkSrv("srv-fleet-auto", "USER1"),
      mkSrv("srv-fleet-blk", "USER2"),
      mkSrv("srv-fleet-manual", "USER3"),
      mkSrv("srv-fleet-skip", "USER4"),
    ];
    S.fleet.ops.auto_renew = {
      enabled: false, pool_enabled: true, window_h: 24, drain_h: 2,
      force_warn_min: 60, grace_stop_min: 40, force_renew_min: 30, ignore_mine_lw: false,
      enabled_by_id: {
        "h-auto-ok": true, "h-auto-dl": true, "h-manual": false, "h-skip": true,
        "h-blk": true, "h-held": true, "srv-alias": true,
        "srv-fleet-auto": true, "srv-fleet-blk": true, "srv-fleet-manual": false, "srv-fleet-skip": true,
      },
      skip: {
        "h-skip": {lease_end: end, by: "boss"},
        "srv-fleet-skip": {lease_end: end, by: "boss"},
      },
      blocked: {
        "h-blk": "本地盘写入 3.2 GiB",
        "srv-fleet-blk": "平台未登录",
      },
      tried: {}, grace_stop: {},
    };
    const CA = accCtx(S, ADMIN_ME, "#/");
    // 1. 已开自动续租且无阻塞/报错/非 held：alertsOf 静默为 0，KPI 租期抽屉仍展示温和进度徽章
    ok(run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-auto-ok")).length') === 0, "管理员自动续租正常 ready 不应进红警");
    ok(run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-auto-dl")).length') === 0, "管理员自动续租正常 deadline 不应进红警");
    ok(run(CA, 'alertsOf(D.hosts.find(x => x.id === "gpu-pool-1")).length') === 0, "异 ID 升格机自动续租正常不应进红警");
    const dLease = drw(CA, "#/kpi/lease");
    clean(dLease, "#1152 管理员租期 KPI 抽屉");
    has(dLease, "待自动续租", "租期 KPI 抽屉应以温和徽章展示待自动续租");
    has(dLease, "软截止控流", "租期 KPI 抽屉应以温和徽章展示软截止控流");
    has(dLease, "待恢复放行", "租期 KPI 抽屉应展示 held 待恢复放行");
    // 正常等待保留卡片说明，旧快照和截断风险继续进入两个页面的告警栏。
    const waitingView = (why, quiet) => {
      const snap = structuredClone(S), ar = snap.fleet.ops.auto_renew;
      ar.blocked["h-auto-dl"] = why;
      if (quiet !== undefined) ar.blocked_quiet = quiet ? ["h-auto-dl"] : [];
      const C = accCtx(snap, ADMIN_ME, "#/");
      const meta = run(C, 'renewAlertMeta(D.hosts.find(h => h.id === "h-auto-dl"))');
      const card = run(C, 'fleetCard(srvById("h-auto-dl"))');
      const count = run(C, 'homeKpiAlertData(false).items.filter(x => x.html.includes("池控流正常")).length');
      const banners = ["#/", "#/hosts"].map(route => page(C, route).includes("暂未自动续租：" + why));
      return {meta, card, count, banners};
    };
    const wait = waitingView("空出后自动续租", true);
    ok(wait.meta.autoQuiet && !wait.meta.kind && wait.meta.badge.cls === "b-ok", "等待空闲应保持正常徽章");
    ok(!wait.count && !wait.banners.some(Boolean), "正常等待不计入告警或显示顶部横幅");
    has(wait.card, 'var(--muted)">空出后自动续租', "卡片保留中性说明");
    for (const risk of [waitingView("预计超过到期", false), waitingView("在跑任务")]) {
      ok(risk.meta.kind === "blk" && risk.count === 1 && risk.banners.every(Boolean), "截断风险与旧快照保留横幅和告警计数");
    }
    // 2. 真需人工介入场景全部保留进红警并写清原因
    const alManual = run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-manual")).map(a => a.msg)').join("\n");
    has(alManual, "到主机页点「预备续租」", "未开自动续租临期应进红警");
    const alSkip = run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-skip")).map(a => a.msg)').join("\n");
    has(alSkip, "本期不续", "设了本期不续临期应进红警并标明原因");
    const alBlk = run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-blk")).map(a => a.msg)').join("\n");
    has(alBlk, "本地盘写入 3.2 GiB", "自动续租受阻应进红警并写清阻塞原因");
    const alHeld = run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-held")).map(a => a.msg)').join("\n");
    has(alHeld, "恢复放行", "held 待放行应进红警并提示点击恢复放行");
    const alOther = run(CA, 'alertsOf(D.hosts.find(x => x.id === "h-other")).map(a => a.msg)').join("\n");
    has(alOther, "请在外平台手动续租或提前迁移任务", "外租机临期应保留提醒");
    // 旧快照（缺 enabled_by_id 且 enabled=true）也不得把外租机误判为自动续租
    ok(run(CA, `(() => { const ar = D.fleet.ops.auto_renew, oldMap = ar.enabled_by_id, oldEn = ar.enabled;
      delete ar.enabled_by_id; ar.enabled = true;
      const r = alertsOf(D.hosts.find(x => x.id === "h-other")).map(a => a.msg).join("\\n");
      ar.enabled_by_id = oldMap; ar.enabled = oldEn; return r; })()`).includes("请在外平台手动续租"), "旧快照 enabled=true 绝不可将外租机静默");
    // 3. 批量续租部分成功（Codex P2 回归）：A（srv-alias/gpu-pool-1）已 ka=true 恢复成功，B（h-manual）报错停下
    const batchRes = run(CA, `(() => {
      const hA = D.hosts.find(x => x.id === "gpu-pool-1"), hB = D.hosts.find(x => x.id === "h-manual");
      const sA = srvById("srv-alias"), sB = srvById("h-manual");
      const oldEndA = hA.lease_end, oldSrvEndA = sA.lease_end;
      hA.lease_end = sA.lease_end = D.generated + 7 * 86400;
      D.fleet.ops.op = {
        kind: "renew", active: false, error: "克隆提交失败",
        ids: ["srv-alias", "h-manual"],
        steps: [{name: "登录", state: "ok"}, {name: "克隆重开", state: "err", note: "克隆提交失败"}],
        servers: {"srv-alias": {stopped: true, up: true, ka: true}, "h-manual": {stopped: true, up: true}},
      };
      const partFail = {
        alA: alertsOf(hA).map(a => a.msg),
        alB: alertsOf(hB).map(a => a.msg),
        falAll: fleetAlerts(true, false),
        dotA: hostDot(hA), dotB: hostDot(hB),
        fDotA: fDot(sA), fDotB: fDot(sB),
        chipA: renewChip(hA), chipB: renewChip(hB),
        kpiA: homeKpiLeaseRow(hA, false).badge.label,
        kpiB: homeKpiLeaseRow(hB, false).badge.label,
        panelA: fPanel(sA).h, panelB: fPanel(sB).h,
      };
      // 批量进行中：已 ka=true 的 A 不再显示续租中，进行中的 B 仍显示续租中
      D.fleet.ops.op = {
        kind: "renew", active: true, error: null,
        ids: ["srv-alias", "h-manual"],
        steps: [{name: "续租", state: "run"}],
        servers: {"srv-alias": {ka: true}},
      };
      const inProg = {chipA: renewChip(hA), chipB: renewChip(hB), busyA: fBusy(sA), busyB: fBusy(sB)};
      // 单台/整批成功（无 error）：fPanel 仍展示续租完成面板供点「知道了」
      D.fleet.ops.op = {
        kind: "renew", active: false, error: null,
        ids: ["h-manual"],
        steps: [{name: "续租", state: "ok"}],
        servers: {"h-manual": {ka: true}},
      };
      const donePanelB = fPanel(sB).h;
      // 原型链防护与 ka 批操作同口径，以及异 ID 升格机自身失败（无 ka）时正常报红警
      const protoSafe = !renewOpDone({kind: "ka", servers: {}}, "toString") && renewOpDone({kind: "ka", servers: {"srv-alias": {ka: true}}}, "srv-alias");
      D.fleet.ops.op = {kind: "renew", active: false, error: "克隆提交失败", ids: ["srv-alias"], steps: [{name: "续租", state: "err"}], servers: {"srv-alias": {up: true}}};
      const aliasFail = alertsOf(hA).map(a => a.msg).join("\\n");
      D.fleet.ops.op = null;
      hA.lease_end = oldEndA; sA.lease_end = oldSrvEndA;
      return {partFail, inProg, donePanelB, protoSafe, aliasFail};
    })()`);
    ok(batchRes.partFail.alA.length === 0, "批量续租中已 ka=true 的 A 不应产生红警：" + JSON.stringify(batchRes.partFail.alA));
    ok(!batchRes.partFail.falAll.some(m => m.includes("srv-alias") && m.includes("克隆提交失败")), "已成功的 A 不应进 fleetAlerts 报错");
    ok(batchRes.partFail.dotA === "var(--ok)" && batchRes.partFail.fDotA === "var(--ok)", "已成功的 A 状态点不应标红或标黄");
    ok(!batchRes.partFail.chipA.includes("续租停下") && batchRes.partFail.kpiA !== "续租停下", "已成功的 A 不应显示「续租停下」");
    ok(batchRes.partFail.panelA === "", "已成功的 A 详情页不应误展整批红色报错面板");
    has(batchRes.partFail.alB.join("\n"), "克隆提交失败", "失败的 B 应保留续租出错停下红警");
    ok(batchRes.partFail.falAll.some(m => m.includes("h-manual") && m.includes("克隆提交失败")), "失败的 B 应进 fleetAlerts 报错");
    ok(batchRes.partFail.dotB === "var(--bad)", "失败的 B hostDot 应标红：" + batchRes.partFail.dotB);
    has(batchRes.partFail.chipB, "续租停下", "失败的 B renewChip 应显示「续租停下」");
    ok(batchRes.partFail.kpiB === "续租停下", "失败的 B 租期抽屉徽章应显示「续租停下」");
    has(batchRes.partFail.panelB, "续租停下了", "失败的 B 详情页应展示续租停下标题");
    has(batchRes.partFail.panelB, "克隆提交失败", "失败的 B 详情页应展示完整错误面板");
    ok(!batchRes.inProg.chipA.includes("续租中") && batchRes.inProg.busyA === "", "批量进行中已完成 A 不再显示续租中");
    has(batchRes.inProg.chipB, "续租中", "批量进行中未完成 B 应显示续租中");
    has(batchRes.inProg.busyB, "续租中", "批量进行中未完成 B 卡片应显示续租中");
    has(batchRes.donePanelB, "续租完成", "整批成功时单机面板仍应保留续租完成供确认收起");
    ok(batchRes.protoSafe, "renewOpDone 应兼容 ka 操作且拦截原型链属性");
    has(batchRes.aliasFail, "克隆提交失败", "异 ID 升格机未完成 ka 时报错停下应正常进红警");
    // 4. 组内服务器 fleetAlerts 与 fDot 同口径：自动续租正常静默、受阻/未开/本期不续报警、首页不与升格机重复
    const falAll = run(CA, "fleetAlerts(true, false)");
    ok(!falAll.some(m => m.includes("srv-fleet-auto")), "已开自动续租且无阻塞的组内机不应进 fleetAlerts：" + JSON.stringify(falAll));
    ok(!falAll.some(m => m.includes("h-auto-ok") || m.includes("h-auto-dl")), "自动续租正常的升格机不应进 fleetAlerts");
    ok(falAll.some(m => m.includes("srv-fleet-blk") && m.includes("平台未登录")), "组内机自动续租受阻应进 fleetAlerts");
    ok(falAll.some(m => m.includes("srv-fleet-manual") && m.includes("需在平台续租")), "组内机未开自动续租临期应进 fleetAlerts");
    ok(falAll.some(m => m.includes("srv-fleet-skip") && m.includes("本期不续")), "组内机设了本期不续临期应进 fleetAlerts");
    ok(run(CA, 'fDot(srvById("srv-fleet-auto"))') === "var(--ok)", "自动续租正常的组内机 fDot 应保持绿点");
    ok(run(CA, 'fDot(srvById("srv-fleet-blk"))') === "var(--warn)", "自动续租受阻的组内机 fDot 应为黄点");
    // 首页 homeKpiAlertData(false) 对受阻升格机 h-blk 只计 1 次（不重复）
    const homeItems = run(CA, "homeKpiAlertData(false).items.map(x => x.html)");
    ok(homeItems.filter(x => x.includes("自动受阻机") || x.includes("h-blk")).length === 1, "首页受阻升格机不应由 alertsOf 与 fleetAlerts 双重告警：" + JSON.stringify(homeItems));
    // 5. 普通用户 D.fleet.scope="self"（严格按 SELF_FLEET_KEYS，不含 pool_id/host_id/promoted）：
    //    异 ID 升格池机（经 h.platform.fleet_id 关联）、已撤权剥离 pool_id 的池机（manage.hosted=true）与无 h 的托管机均静默，未入池自管机保留提醒
    const SSelf = JSON.parse(JSON.stringify(OVU));
    SSelf.hosts = [
      mkHost("gpu-pool-u1", "池内异ID机", {pool_id: "p1", pool_label: "A100 池", platform: {pool: "pub", fleet_id: "srv-u-pool-alias"}}),
      mkHost("gpu-pool-revoked", "已撤权池机", {pool_id: null, pool_label: null, platform: {pool: "pub", fleet_id: "srv-u-revoked"}}),
      mkHost("gpu-hosted-direct", "托管直标机", {pool_id: null, pool_label: null, manage: {hosted: true}}),
    ];
    SSelf.fleet = {
      scope: "self", error: null, mine: [],
      servers: [
        mkSrv("srv-u-pool-alias", "AMY", {lease_end: end, manage: {hosted: true, on: false, state: "hosted"}}),
        mkSrv("srv-u-revoked", "AMY", {lease_end: end, manage: {hosted: true, on: false, state: "hosted"}}),
        mkSrv("srv-u-other-hosted", "AMY", {lease_end: end, manage: {hosted: true, on: false, state: "hosted"}}),
        mkSrv("u-own-srv", "AMY", {lease_end: end, manage: {hosted: false, on: false, state: "opt_out"}}),
      ],
    };
    const CSelf = accCtx(SSelf, {...USER_ME, name: "amy", fleet_person: "AMY"}, "#/");
    const falSelf = run(CSelf, "fleetAlerts(true, false)");
    ok(!falSelf.some(m => m.includes("srv-u-pool-alias")), "真实 SELF_FLEET_KEYS 下普通用户异 ID 升格池机不应弹红警：" + JSON.stringify(falSelf));
    ok(!falSelf.some(m => m.includes("srv-u-revoked")), "已撤权剥离 pool_id 但 manage.hosted=true 的池机不应进 fleetAlerts：" + JSON.stringify(falSelf));
    ok(!falSelf.some(m => m.includes("srv-u-other-hosted")), "普通用户 self fleet 中已被托管升格且不可见的服务器不应弹红警：" + JSON.stringify(falSelf));
    ok(falSelf.some(m => m.includes("u-own-srv") && m.includes("需在平台续租")), "普通用户 self fleet 中未入池服务器临期应保留提醒：" + JSON.stringify(falSelf));
    const revokedSelfCheck = run(CSelf, `(() => {
      const hRev = D.hosts.find(x => x.id === "gpu-pool-revoked");
      const hDir = D.hosts.find(x => x.id === "gpu-hosted-direct");
      return {
        revSelf: isSelfLeaseHost(hRev), revAl: alertsOf(hRev),
        dirSelf: isSelfLeaseHost(hDir), dirAl: alertsOf(hDir),
      };
    })()`);
    ok(revokedSelfCheck.revSelf === false && revokedSelfCheck.revAl.length === 0, "已撤权剥离 pool_id 的历史池机不得误判为本人自管机或弹红警：" + JSON.stringify(revokedSelfCheck));
    ok(revokedSelfCheck.dirSelf === false && revokedSelfCheck.dirAl.length === 0, "带 manage.hosted=true 的主机不得误判为普通用户本人自管机：" + JSON.stringify(revokedSelfCheck));

    // 6. R2 熔断与红队 11 项全覆盖：已过期 / tried 熔断与 ok=null 悬空 / 抢卡阻塞 / 3 机批量 [A,B,C] /
    //    普通开保活失败 / 升格机仅平台侧有租期 / 借用机 needKa / 旧快照池级关闭 / 续登冷却晚于租期 / 原型键 / 本期不续+预备三处一致
    const edgeRes = run(CA, `(() => {
      const hOk = D.hosts.find(x => x.id === "h-auto-dl"), sFleet = srvById("srv-fleet-auto");
      const hMan = D.hosts.find(x => x.id === "h-manual"), sMan = srvById("h-manual");
      const sAlias = srvById("srv-alias"), hAlias = D.hosts.find(x => x.id === "gpu-pool-1");
      const origEndH = hOk.lease_end, origEndS = sFleet.lease_end, origRn = hOk.renew;
      const ar = D.fleet.ops.auto_renew, origSess = D.fleet.ops.session, origBoot = D.fleet.ops.boot, origGrab = D.fleet.ops.grab;
      // 6a. 已过期（leaseLeft <= 0）即使开启自动续租且 blocked/op 均空，alertsOf/fleetAlerts 必报红警，KPI 徽章标红「已过期」
      hOk.lease_end = D.generated - 600; hOk.renew = null;
      sFleet.lease_end = D.generated - 600;
      const expNormal = {
        alH: alertsOf(hOk).map(a => a.msg).join("\\n"),
        alF: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n"),
        dotH: hostDot(hOk), fDotS: fDot(sFleet),
        kpiH: homeKpiLeaseRow(hOk, false).badge,
      };
      hOk.renew = {stage: "ready", state: "ready", auto: true, why: "已排空"};
      const expReady = {
        alH: alertsOf(hOk).map(a => a.msg).join("\\n"),
        kpiH: homeKpiLeaseRow(hOk, false).badge,
      };
      hOk.lease_end = origEndH; hOk.renew = origRn; sFleet.lease_end = origEndS;

      // 6b. auto_renew.tried 失败熔断 + ok=null 重启悬空（op 清空时必报，op 真在跑 renew 时不误报）
      ar.tried = {
        "h-auto-dl": {lease_end: origEndH, force: {t: D.generated - 120, ok: false, err: "强续配额满"}},
        "srv-fleet-auto": {lease_end: origEndS, gentle: {t: D.generated - 120, ok: false, err: "提交超时"}},
      };
      const oldBlk = ar.blocked;
      ar.blocked = {...oldBlk, "h-auto-dl": "在跑任务（train）"};
      const tryFailRes = {
        alForce: alertsOf(hOk).map(a => a.msg).join("\\n"),
        kpiForce: homeKpiLeaseRow(hOk, false),
        alGentleF: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n"),
      };
      // ok=null 悬空（无在途 renew）
      ar.tried = {"h-auto-dl": {lease_end: origEndH, force: {t: D.generated - 300, ok: null, err: null}}};
      ar.blocked = oldBlk;
      const stuckForceAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      // 真正在跑 renew 时 ok=null 不误报悬空
      D.fleet.ops.op = {kind: "renew", active: true, error: null, ids: ["h-auto-dl"], steps: [{name: "续租", state: "run"}], servers: {}};
      const runningNullAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      D.fleet.ops.op = null;
      // gentle ok=null 且关强续（force_renew_min=0）
      const origForceM = ar.force_renew_min;
      ar.force_renew_min = 0;
      ar.tried = {"srv-fleet-auto": {lease_end: origEndS, gentle: {t: D.generated - 300, ok: null, err: null}}};
      const stuckGentleF = fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n");
      ar.force_renew_min = origForceM;
      // 旧期号的 tried 与原型链属性不得误触发
      ar.tried = {"h-auto-dl": {lease_end: origEndH - 7 * 86400, force: {ok: false, err: "旧期号"}}};
      const staleTryOk = alertsOf(hOk).length === 0 && !autoRenewTryFail(["toString", "constructor"], origEndH);
      ar.tried = {};

      // 6c. 抢卡占用（needs_reconcile / cleanup_failed，含 new_sid 新机）阻断自动续租不得静默且不承诺强续；waiting 不阻断静默
      D.fleet.ops.grab = {counts: {attention: 1}, by_sid: {"h-auto-dl": {id: "g1", status: "needs_reconcile"}, "srv-fleet-auto": {id: "g2", status: "waiting"}}};
      ar.blocked = {...oldBlk, "h-auto-dl": "在跑任务（train）"};
      const grabRes = {
        alRec: alertsOf(hOk).map(a => a.msg).join("\\n"),
        kpiRec: homeKpiLeaseRow(hOk, false).badge,
        alWaitF: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")),
      };
      // 仅按源机键索引但带 new_sid 指向目标新机（cleanup_failed）时也必须阻断新机自动续租
      D.fleet.ops.grab = {counts: {attention: 1}, by_sid: {"src-old-sid": {id: "g3", status: "cleanup_failed", new_sid: "h-auto-dl"}}};
      const grabNewSidAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      // grabSummary() 从 GRAB.data 构建时同样将 cleanup_failed 的 attempt.new_sid 索引进 by_sid
      const oldGrabData = GRAB.data;
      GRAB.data = {
        summary: {waiting: 0, running: 0, paused: 0, attention: 1},
        tasks: [{id: "g4", sid: "src-old-sid", status: "cleanup_failed", target_pool: "p-a", mode: "migrate", attempt: {new_sid: "h-auto-dl"}}],
      };
      const grabSummaryNewSid = {
        bySidHit: grabSummary().by_sid["h-auto-dl"]?.status || "",
        al: alertsOf(hOk).map(a => a.msg).join("\\n"),
      };
      GRAB.data = oldGrabData;
      ar.blocked = oldBlk; D.fleet.ops.grab = origGrab;

      // 6d. needs_ka=true（含借用机绝不误提继续恢复按钮，优先级压过 blocked，且在途 renew/ka 进行中不误报）
      D.fleet.ops.boot = {...(origBoot || {}), "h-auto-dl": {needs_ka: true}, "srv-fleet-auto": {needs_ka: true}};
      ar.blocked = {...oldBlk, "h-auto-dl": "请先完成远端恢复"};
      const kaRes = {
        alH: alertsOf(hOk).map(a => a.msg).join("\\n"),
        alF: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n"),
        kpiH: homeKpiLeaseRow(hOk, false).badge.label,
      };
      // 在途 renew / ka 期间后端先置 pending_ka/needs_ka，不得误弹「请先点击继续恢复」红警
      D.fleet.ops.op = {kind: "renew", active: true, error: null, ids: ["h-auto-dl"], steps: [{name: "拉起 worker", state: "run"}], servers: {"h-auto-dl": {up: true}}};
      ar.blocked = oldBlk;
      const kaInFlightRenew = {al: alertsOf(hOk).map(a => a.msg), kpi: homeKpiLeaseRow(hOk, false).badge.label};
      D.fleet.ops.op = {kind: "ka", active: true, error: null, ids: ["h-auto-dl"], steps: [{name: "恢复 worker", state: "run"}], servers: {"h-auto-dl": {}}};
      const kaInFlightKa = {al: alertsOf(hOk).map(a => a.msg), kpi: homeKpiLeaseRow(hOk, false).badge.label};
      D.fleet.ops.op = null;
      ar.blocked = {...oldBlk, "h-auto-dl": "请先完成远端恢复"};
      hOk.borrow = {holder: "OWNER", until: origEndH};
      const kaBorrowAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      hOk.borrow = null; ar.blocked = oldBlk; D.fleet.ops.boot = origBoot;

      // 6e. 平台会话不可用：tripped 与退避/冷却晚于到期时刻均破除静默且不承诺强续
      D.fleet.ops.session = {logged_in: false, state: "expired", auto_relogin: true, tripped: true};
      ar.blocked = {...oldBlk, "h-auto-dl": "平台自动续登已熔断"};
      const sessRes = {
        alH: alertsOf(hOk).map(a => a.msg).join("\\n"),
        alF: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n"),
      };
      D.fleet.ops.session = {logged_in: false, state: "expired", auto_relogin: true, tripped: false, backoff: {attempts: 2, next_retry_at: origEndH + 600}};
      const sessBoLateAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      D.fleet.ops.session = {logged_in: false, state: "expired", auto_relogin: true, tripped: false, cooldown_until: origEndS + 600};
      const sessCoolLateF = fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")).join("\\n");
      ar.blocked = oldBlk; D.fleet.ops.session = origSess;

      // 6f. window_h=0 且 force_renew_min=0（后端不会触发任何自动续租段）不得静默
      const origWin = ar.window_h;
      ar.window_h = 0; ar.force_renew_min = 0;
      const zeroSchedAl = alertsOf(hOk).map(a => a.msg).join("\\n");
      ar.window_h = origWin; ar.force_renew_min = origForceM;

      // 6g. 3 机批量续租 [A=srv-alias, B=h-manual, C=srv-fleet-auto]（按后端 fleetops.start 真实预置全部空字典 {}）：
      //     A 已 ka，B 失败（含 stop_sent:false 与空字典），C 未轮到空字典绝不背锅
      const oldEndAlias = hAlias.lease_end, oldEndSAlias = sAlias.lease_end;
      hAlias.lease_end = sAlias.lease_end = D.generated + 7 * 86400;
      D.fleet.ops.op = {
        kind: "renew", active: false, error: "B 提交失败",
        ids: ["srv-alias", "h-manual", "srv-fleet-auto"],
        steps: [{name: "克隆重开", state: "err", note: "B 提交失败"}],
        servers: {"srv-alias": {stopped: true, up: true, ka: true}, "h-manual": {stopped: true}, "srv-fleet-auto": {}},
      };
      const threeBatch = {
        aAl: alertsOf(hAlias), bAl: alertsOf(hMan).map(a => a.msg).join("\\n"),
        cFal: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")),
        cPanel: fPanel(sFleet).h, bPanel: fPanel(sMan).h,
      };
      // B 在 _srv 前抛错（后端预置 {A:{ka:true}, B:{}, C:{}}）与 B 写 stop_sent:false 时，均精准归因给 B 不波及 C
      const opPreSrvEmpty = {kind: "renew", active: false, error: "B 配额满", ids: ["srv-alias", "h-manual", "srv-fleet-auto"], servers: {"srv-alias": {ka: true}, "h-manual": {}, "srv-fleet-auto": {}}};
      const opStopFalse = {kind: "renew", active: false, error: "B 停机失败", ids: ["srv-alias", "h-manual", "srv-fleet-auto"], servers: {"srv-alias": {ka: true}, "h-manual": {stop_sent: false}, "srv-fleet-auto": {}}};
      const opAllEmptyRenew = {kind: "renew", active: false, error: "登录失败", ids: ["srv-alias", "h-manual", "srv-fleet-auto"], servers: {"srv-alias": {}, "h-manual": {}, "srv-fleet-auto": {}}};
      const opAllEmptyKa = {kind: "ka", active: false, error: "首台保活错", ids: ["srv-alias", "h-manual", "srv-fleet-auto"], servers: {"srv-alias": {}, "h-manual": {}, "srv-fleet-auto": {}}};
      const preSrvFail = {
        bFail: renewOpFailedFor(opPreSrvEmpty, "h-manual"),
        cFail: renewOpFailedFor(opPreSrvEmpty, "srv-fleet-auto"),
        bStopFalse: renewOpFailedFor(opStopFalse, "h-manual"),
        cStopFalse: renewOpFailedFor(opStopFalse, "srv-fleet-auto"),
        allEmptyRenew: ["srv-alias", "h-manual", "srv-fleet-auto"].map(i => renewOpFailedFor(opAllEmptyRenew, i)),
        allEmptyKa: ["srv-alias", "h-manual", "srv-fleet-auto"].map(i => renewOpFailedFor(opAllEmptyKa, i)),
      };
      // 6h. 普通组内机开保活失败（5 天租期、非受管、非 needs_ka）不归入续租恢复红警
      sFleet.lease_end = D.generated + 5 * 86400;
      D.fleet.ops.op = {kind: "ka", active: false, error: "卡上有实验", ids: ["srv-fleet-auto"], steps: [{name: "开保活", state: "err"}], servers: {"srv-fleet-auto": {}}};
      const plainKaRes = {
        fal: fleetAlerts(true, false).filter(m => m.includes("srv-fleet-auto")),
        dot: fDot(sFleet),
      };
      D.fleet.ops.op = null;
      sFleet.lease_end = origEndS; hAlias.lease_end = oldEndAlias; sAlias.lease_end = oldEndSAlias;

      // 6i. 升格机仅平台侧有 lease_end（h.lease_end=null）时首页去重不漏报
      const oldHSkipEnd = D.hosts.find(x => x.id === "h-skip").lease_end;
      D.hosts.find(x => x.id === "h-skip").lease_end = null;
      const srvOnlyLeaseItems = homeKpiAlertData(false).items.map(x => x.html).filter(t => t.includes("本期不续机") || t.includes("h-skip"));
      D.hosts.find(x => x.id === "h-skip").lease_end = oldHSkipEnd;

      // 6j. 旧快照缺 enabled_by_id 时池主机优先看 pool_enabled（不被全局 enabled=true 覆盖）
      const oldMap = ar.enabled_by_id, oldEn = ar.enabled, oldPoolEn = ar.pool_enabled;
      delete ar.enabled_by_id; ar.enabled = true; ar.pool_enabled = false;
      const poolOffOverride = {on: slotAutoRenewOn(hOk), al: alertsOf(hOk).map(a => a.msg).join("\\n")};
      ar.enabled_by_id = oldMap; ar.enabled = oldEn; ar.pool_enabled = oldPoolEn;

      // 6k. 原型链键（constructor）防护与「本期不续 + 已预备」三处口径一致
      const protoBlockSafe = autoRenewBlockReason({id: "constructor"}) === "" && grabTaskForSrv("constructor") === null && !needsKa({id: "constructor"});
      const hSkip = D.hosts.find(x => x.id === "h-skip"), sSkip = srvById("h-skip");
      const oldSkipRn = hSkip.renew;
      hSkip.renew = {stage: "deadline", mode: "deadline", state: "waiting", why: "软截止控流"};
      const skipPrepSync = {
        hostAl: alertsOf(hSkip).map(a => a.msg).join("\\n"),
        fleetAl: fleetLeaseAlert(sSkip) || "",
        kpiBadge: homeKpiLeaseRow(hSkip, false).badge.label,
      };
      hSkip.renew = oldSkipRn;

      // 6l. 卡片与详情抽屉消费 renewAlertMeta().note（死会话/抢卡占用/待恢复并存 blocked 时绝不承诺临期强续）
      const sOk = srvById("h-auto-dl");
      ar.blocked = {...oldBlk, "h-auto-dl": "在跑任务（train）"};
      D.fleet.ops.session = {logged_in: false, state: "expired", auto_relogin: true, tripped: true};
      const cardSess = {
        host: hostCard(hOk, {mode: "page"}),
        fleet: fleetCard(sOk),
        drw: srvDrawer("h-auto-dl"),
      };
      D.fleet.ops.session = origSess;
      D.fleet.ops.grab = {counts: {attention: 1}, by_sid: {"h-auto-dl": {id: "g9", status: "cleanup_failed"}}};
      const cardGrab = {
        host: hostCard(hOk, {mode: "page"}),
        fleet: fleetCard(sOk),
        drw: srvDrawer("h-auto-dl"),
      };
      D.fleet.ops.grab = origGrab;
      D.fleet.ops.boot = {...(origBoot || {}), "h-auto-dl": {needs_ka: true}};
      const cardKa = {
        host: hostCard(hOk, {mode: "page"}),
        fleet: fleetCard(sOk),
        drw: srvDrawer("h-auto-dl"),
      };
      D.fleet.ops.boot = origBoot;
      ar.blocked = oldBlk;

      // 6m. 管理员视角 member_auto 主机普通开保活失败（非受管 SCM、非 needs_ka）不误报续租恢复红警
      const hMem = {...hOk, id: "h-mem-ka", label: "组员托管机", pool_id: null, pool_label: null, lease_end: D.generated + 5 * 86400, host_kind: "member", caps: {...hOk.caps, source: "member", tenancy: "member"}, platform: {pool: "pub", fleet_id: "srv-mem-ka"}, renew: null};
      const sMem = {...sFleet, id: "srv-mem-ka", holder: "MEMKA", mine: false, promoted: false, lease_end: D.generated + 5 * 86400, manage: {hosted: false, on: true, state: "running"}};
      D.hosts.push(hMem); D.fleet.servers.push(sMem);
      D.fleet.ops.op = {kind: "ka", active: false, error: "卡上有实验", ids: ["srv-mem-ka"], steps: [{name: "开保活", state: "err"}], servers: {"srv-mem-ka": {}}};
      const memKaRes = {
        alH: alertsOf(hMem).map(a => a.msg),
        fal: fleetAlerts(true, false).filter(m => m.includes("srv-mem-ka")),
      };
      D.fleet.ops.op = null;
      D.hosts.pop(); D.fleet.servers.pop();

      // 6n. 借用机同时存在于 D.hosts 与 D.fleet.servers 且触发 needs_ka 时，首页 homeKpiAlertData 去重只计 1 次
      const hBor = {...hOk, id: "srv-bor-dup", label: "借用去重机", pool_id: null, pool_label: null, borrow: {holder: "OWNER", until: origEndH}, platform: {pool: "pub", fleet_id: "srv-bor-dup"}, renew: null};
      const sBor = {...sFleet, id: "srv-bor-dup", holder: "OWNER", mine: false, promoted: false, lease_end: origEndH, borrow: {holder: "OWNER", until: origEndH}};
      D.hosts.push(hBor); D.fleet.servers.push(sBor);
      D.fleet.ops.boot = {...(origBoot || {}), "srv-bor-dup": {needs_ka: true}};
      const borrowDedupItems = homeKpiAlertData(false).items.map(x => x.html).filter(t => t.includes("借用去重机") || t.includes("srv-bor-dup"));
      D.fleet.ops.boot = origBoot;
      D.hosts.pop(); D.fleet.servers.pop();

      return {expNormal, expReady, tryFailRes, stuckForceAl, runningNullAl, stuckGentleF, staleTryOk, grabRes, grabNewSidAl, grabSummaryNewSid, kaRes, kaInFlightRenew, kaInFlightKa, kaBorrowAl, sessRes, sessBoLateAl, sessCoolLateF, zeroSchedAl, threeBatch, preSrvFail, plainKaRes, srvOnlyLeaseItems, poolOffOverride, protoBlockSafe, skipPrepSync, cardSess, cardGrab, cardKa, memKaRes, borrowDedupItems};
    })()`);
    has(edgeRes.expNormal.alH, "已过期且自动续租不再触发", "开启自动续租但已过期的主机必须保留红警");
    has(edgeRes.expNormal.alF, "已过期且自动续租不再触发", "开启自动续租但已过期的组内机必须进 fleetAlerts 红警");
    ok(edgeRes.expNormal.dotH === "var(--warn)" && edgeRes.expNormal.fDotS === "var(--warn)", "已过期主机状态点不得保持正常绿点");
    ok(edgeRes.expNormal.kpiH.cls === "b-bad" && edgeRes.expNormal.kpiH.label === "已过期", "已过期主机 KPI 徽章应标红「已过期」");
    has(edgeRes.expReady.alH, "租期已过，自动续租不再触发", "已过期且 ready 的自动续租主机必须保留红警");
    ok(edgeRes.expReady.kpiH.cls === "b-bad" && edgeRes.expReady.kpiH.label === "已过期", "已过期 ready 主机 KPI 徽章绝不标绿待自动续租");
    has(edgeRes.tryFailRes.alForce, "临期强续已失败并暂停（强续配额满）", "force 强续失败暂停即使 op.json 清空也必须优先于普通 blocked 进红警");
    ok(edgeRes.tryFailRes.kpiForce.badge.label === "自动续租失败", "tried 强续失败时 KPI 徽章应标「自动续租失败」");
    has(edgeRes.tryFailRes.alGentleF, "自动续租温和段已失败并暂停（提交超时）", "gentle 温和段失败暂停且 blocked 为空时组内机应保留红警");
    has(edgeRes.stuckForceAl, "异常中断未完成", "服务重启留下 force ok=null 悬空记录时必须破除静默");
    ok(edgeRes.runningNullAl === "", "在途 renew 进行中的 ok=null 不应误报悬空失败：" + edgeRes.runningNullAl);
    has(edgeRes.stuckGentleF, "异常中断未完成", "关闭强续且 gentle ok=null 悬空时组内机必须破除静默");
    ok(edgeRes.staleTryOk, "跨租期旧 tried 记录与原型链属性不得误触发红警");
    has(edgeRes.grabRes.alRec, "自动抢卡占用中（待核对），自动续租已暂停，请先在抢卡队列完成核对/善后再处理续租", "抢卡待核对阻断自动续租时临期必报红警并提示先完成抢卡核对/善后");
    ok(!edgeRes.grabRes.alRec.includes("或手动续租"), "抢卡阻断文案绝不能误导点击无法执行的手动续租：" + edgeRes.grabRes.alRec);
    ok(!edgeRes.grabRes.alRec.includes("将于到期前"), "抢卡阻断时绝不能误承诺临期强续：" + edgeRes.grabRes.alRec);
    ok(edgeRes.grabRes.kpiRec.cls === "b-bad" && edgeRes.grabRes.kpiRec.label === "抢卡待核对", "抢卡待核对 KPI 徽章应标红");
    ok(edgeRes.grabRes.alWaitF.length === 0, "普通守候中 waiting 抢卡不阻断自动续租静默：" + JSON.stringify(edgeRes.grabRes.alWaitF));
    has(edgeRes.grabNewSidAl, "请先在抢卡队列完成核对/善后再处理续租", "按源机索引且携带 new_sid 的 cleanup_failed 抢卡必须阻断目标新机自动续租");
    ok(edgeRes.grabSummaryNewSid.bySidHit === "cleanup_failed", "grabSummary() 必须为 cleanup_failed 任务的 attempt.new_sid 建立 by_sid 索引");
    has(edgeRes.grabSummaryNewSid.al, "请先在抢卡队列完成核对/善后再处理续租", "grabSummary() 命中 new_sid 后目标新机必须破除静默");
    has(edgeRes.kaRes.alH, "继续恢复", "needs_ka 待恢复的临期主机不得静默");
    ok(!edgeRes.kaRes.alH.includes("将于到期前"), "needs_ka 待恢复时绝不能误承诺临期强续：" + edgeRes.kaRes.alH);
    has(edgeRes.kaRes.alF, "待恢复", "needs_ka 待恢复的临期组内机不得静默");
    ok(edgeRes.kaRes.kpiH === "worker 待恢复", "needs_ka 主机 KPI 徽章应显示「worker 待恢复」");
    ok(edgeRes.kaInFlightRenew.al.length === 0 && edgeRes.kaInFlightRenew.kpi === "续租中", "在途 renew 阶段已置 needs_ka 时不得误报需人工继续恢复：" + JSON.stringify(edgeRes.kaInFlightRenew));
    ok(edgeRes.kaInFlightKa.al.length === 0 && edgeRes.kaInFlightKa.kpi === "续租中", "在途 ka 恢复阶段不得误报需人工继续恢复：" + JSON.stringify(edgeRes.kaInFlightKa));
    has(edgeRes.kaBorrowAl, "等待看板采集恢复", "借用机 needs_ka 应提示等待看板采集恢复");
    ok(!edgeRes.kaBorrowAl.includes("点击「继续恢复」"), "借用机 needs_ka 绝不提示不存在的「继续恢复」按钮：" + edgeRes.kaBorrowAl);
    has(edgeRes.sessRes.alH, "平台自动续登已暂停", "会话不可续登的临期主机不得静默");
    ok(!edgeRes.sessRes.alH.includes("将于到期前"), "会话已死时绝不能误承诺临期强续：" + edgeRes.sessRes.alH);
    has(edgeRes.sessRes.alF, "平台自动续登已暂停", "会话不可续登的临期组内机也不得静默");
    has(edgeRes.sessBoLateAl, "平台续登下次自动重试晚于租期到期", "续登重试晚于到期时刻应破除静默");
    has(edgeRes.sessCoolLateF, "平台续登冷却晚于租期到期", "续登冷却晚于到期时刻组内机应破除静默");
    has(edgeRes.zeroSchedAl, "到期", "window_h=0 且 force_renew_min=0 时自动续租不会触发，临期不得静默");
    ok(edgeRes.threeBatch.aAl.length === 0, "3 机批量中已成功 A 零红警");
    has(edgeRes.threeBatch.bAl, "B 提交失败", "3 机批量中失败 B 正常报红警");
    ok(edgeRes.threeBatch.cFal.length === 0 && edgeRes.threeBatch.cPanel === "", "3 机批量预置空字典 C 不应继承 B 的失败或错面板：" + JSON.stringify(edgeRes.threeBatch));
    has(edgeRes.threeBatch.bPanel, "B 提交失败", "3 机批量中失败 B 详情面板正常显示");
    ok(edgeRes.preSrvFail.bFail === true && edgeRes.preSrvFail.cFail === false, "全预置空字典下 B 在写 _srv 前失败应精准归因 B 而不波及 C");
    ok(edgeRes.preSrvFail.bStopFalse === true && edgeRes.preSrvFail.cStopFalse === false, "B 写 stop_sent:false 时仍算已开始执行，精准归因 B 而不波及 C");
    ok(JSON.stringify(edgeRes.preSrvFail.allEmptyRenew) === "[true,true,true]", "renew 前置失败且全空字典应归因全批：" + JSON.stringify(edgeRes.preSrvFail.allEmptyRenew));
    ok(JSON.stringify(edgeRes.preSrvFail.allEmptyKa) === "[true,false,false]", "ka 串行失败且全空字典应仅归因首台：" + JSON.stringify(edgeRes.preSrvFail.allEmptyKa));
    ok(edgeRes.plainKaRes.fal.length === 0 && edgeRes.plainKaRes.dot === "var(--ok)", "普通组内机开保活失败不应误报为续租恢复红警：" + JSON.stringify(edgeRes.plainKaRes));
    ok(edgeRes.srvOnlyLeaseItems.length === 1, "升格机仅平台侧有租期时首页去重不得双边漏报：" + JSON.stringify(edgeRes.srvOnlyLeaseItems));
    ok(edgeRes.poolOffOverride.on === false && edgeRes.poolOffOverride.al.includes("到期"), "旧快照池级关闭不得被全局 enabled=true 覆盖");
    ok(edgeRes.protoBlockSafe, "blocked / grab.by_sid / boot 必须防 constructor 原型链穿透");
    has(edgeRes.skipPrepSync.hostAl, "本期不续", "本期不续+已预备时主机告警应保留本期不续");
    has(edgeRes.skipPrepSync.fleetAl, "本期不续", "本期不续+已预备时组内告警应保留本期不续");
    ok(edgeRes.skipPrepSync.kpiBadge === "本期不续", "本期不续+已预备时 KPI 徽章应一致标本期不续");
    for (const [k, html] of Object.entries(edgeRes.cardSess)) {
      has(html, "暂无法自动续租（平台自动续登已暂停）", `死会话并存 blocked 时 ${k} 应展示 renewAlertMeta().note`);
      ok(!html.includes("将于到期前 30 分钟强续"), `死会话并存 blocked 时 ${k} 绝不得误承诺强续`);
    }
    for (const [k, html] of Object.entries(edgeRes.cardGrab)) {
      has(html, "请先在抢卡队列完成核对/善后再处理续租", `抢卡阻断并存 blocked 时 ${k} 应展示抢卡善后提示`);
      ok(!html.includes("将于到期前 30 分钟强续"), `抢卡阻断并存 blocked 时 ${k} 绝不得误承诺强续`);
    }
    for (const [k, html] of Object.entries(edgeRes.cardKa)) {
      has(html, "继续恢复", `needs_ka 并存 blocked 时 ${k} 应展示待恢复提示`);
      ok(!html.includes("将于到期前 30 分钟强续"), `needs_ka 并存 blocked 时 ${k} 绝不得误承诺强续`);
    }
    ok(edgeRes.memKaRes.alH.length === 0 && edgeRes.memKaRes.fal.length === 0, "管理员视角 member_auto 主机普通开保活失败不应误报续租恢复红警：" + JSON.stringify(edgeRes.memKaRes));
    ok(edgeRes.borrowDedupItems.length === 1, "借用机同时存在于 D.hosts 与 D.fleet.servers 时首页告警去重只计 1 次：" + JSON.stringify(edgeRes.borrowDedupItems));
    // #1150 P2-2：未决提交硬熔断与 blocked 并存时，前端必须提示硬熔断停止自动续租，绝不误承诺强续
    const tripRes = run(CA, `(() => {
      const f = fops();
      const prevRec = f.auto_recover, prevAr = f.auto_renew;
      f.auto_recover = { enabled: true, tried: { "srv-trip": { phase: "submitting", submit_sent: true, ok: null, hard_tripped: true } } };
      f.auto_renew = { enabled: true, window_h: 24, force_renew_min: 30, enabled_by_id: { "srv-trip": true }, blocked: { "srv-trip": "上次提交结果未确认，已自动停用待核对" }, skip: {}, tried: {} };
      const srv = { id: "srv-trip", holder: "ALICE", label: "ALICE", pool: "pool-a", lease_end: D.generated + 3600 };
      const meta = renewAlertMeta(null, srv);
      const al = fleetLeaseAlert(srv) || "";
      f.auto_recover = prevRec; f.auto_renew = prevAr;
      return { kind: meta.kind, badge: meta.badge.label, note: meta.note, al };
    })()`);
    ok(tripRes.kind === "submit_trip" && tripRes.badge === "提交待核对", "未决提交应显提交待核对：" + JSON.stringify(tripRes));
    ok(tripRes.al.includes("已自动停用续租") && !tripRes.al.includes("将于到期前"), "未决提交告警绝不误承诺强续：" + tripRes.al);
    ok(!tripRes.note.includes("将于到期前"), "未决提交硬熔断卡片提示绝不误承诺强续：" + tripRes.note);
  });

  ta("overview", "公共固定独立机接入与共享分开，详情只显示状态和入口", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    S.accounts = [
      {name: "boss", person: "Boss", role: "admin"},
      {name: "alice", person: "Alice", role: "user"},
      {name: "bob", person: "Bob", role: "user"},
    ];
    S.pool = {
      pools: [
        {id: "p1", host_id: "pool:p1", label: "演示共有池", exclusive: true, members: ["*"], member_weights: {alice: 2, bob: 0.5}, hosts: [], online: 1, total: 1, gpus: 4, free_gpus: 2, running: 1, queued: 0, queue: {lists: 0, claims: 0, backlog: 0}},
      ],
    };
    const pubHost = {
      id: "pub-sa", label: "实验室固定机", transport: "ssh", platform_kind: "none", share: "private", standalone: true,
      host_kind: "public", shared_count: 0, owner: null, all_users: true, weight_pool: "p1", weight_pool_label: "演示共有池",
      member_weights: {alice: 2, bob: 0.5}, worker_up: true, done: [], log: [],
      caps: {source: "hosts", link: "ssh", ops: ["fetch", "put"], runner: "worker", home: ["local", "pub-sa"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      status: {t: NOW, info: {nproc: 16, gpus: [{i: 0, uuid: "g0", name: "RTX 4090", used: 0, total: 24576, util: 0}], mem: {used: 4, limit: 64}}, running: [], waiting: [], external: [], queues: [], todo: [], overrides: [], voided: []},
    };
    S.hosts = [pubHost, ...(S.hosts || [])];
    const reqs = [];
    const mockFetch = async (url, opt) => {
      const m = (opt && opt.method) || "GET";
      const body = opt && opt.body ? JSON.parse(opt.body) : null;
      reqs.push([m, url, body]);
      if (url === "api/hosts/external/candidates") return {ok: true, status: 200, json: async () => ({candidates: [{name: "alice", person: "Alice"}, {name: "bob", person: "Bob"}, {name: "boss", person: "Boss"}]})};
      if (url === "api/hosts") return {ok: true, status: 200, json: async () => ({hosts: [{...pubHost, users: ["*"]}]})};
      if (url.startsWith("api/hosts/external")) return {ok: true, status: 200, json: async () => ({host: {...pubHost, users: body?.users || ["*"], weight_pool: body?.weight_pool ?? null, member_weights: body?.member_weights ?? pubHost.member_weights}, msg: "已保存"})};
      return {ok: true, status: 200, json: async () => S};
    };
    const A = mkCtx(ctx.ovSrc, S, {filename: "overview.js", me: ADMIN_ME, live: true, fetch: mockFetch});
    A.RR = RR;
    page(A, "#/ext/new");
    const newHtml = el(A, "drwp").innerHTML;
    ok(!/user_scope|weight_mode|成员调度权重/.test(newHtml));
    reqs.length = 0;
    run(A, 'EXT.form.id = "lab-new"; EXT.form.ssh = "u@203.0.113.55"');
    await run(A, 'extAct("save")');
    const post1 = reqs.find(([m, u]) => m === "POST" && u === "api/hosts/external");
    ok(post1 && !["users", "weight_pool", "member_weights"].some(k => k in post1[2]), "接入时不开放团队权限");
    page(A, "#/ext/edit/pub-sa");
    await new Promise(r => setTimeout(r, 10));
    ok(!/user_scope|weight_mode|成员调度权重/.test(el(A, "drwp").innerHTML));
    await run(A, 'extAct("save")');
    const patch = reqs.find(([m]) => m === "PATCH");
    ok(patch && !["users", "weight_pool", "member_weights"].some(k => k in patch[2]), "改机器属性不覆盖共享配置");
    const wall = page(A, "#/hosts/custom");
    has(wall, "去算力池页配置 →");
    const hdAdm = drw(A, "#/host-drw/pub-sa");
    clean(hdAdm, "#1260 管理员主机抽屉");
    has(hdAdm, "开放给全员 · 权重同步自 演示共有池");
    has(hdAdm, 'href="#/pool/shared/edit/pub-sa"');
    ok(!hdAdm.includes("Alice ×"));
    const hpAdm = page(A, "#/host/pub-sa");
    clean(hpAdm, "#1260 管理员主机页");
    has(hpAdm, "权重同步自 演示共有池");
    const SU = JSON.parse(JSON.stringify(OVU));
    SU.hosts = [{...pubHost, all_users: undefined, weight_pool: undefined, weight_pool_label: undefined, member_weights: undefined}];
    const U = accCtx(SU, {...OWNER_ME, hosts: ["pub-sa"]});
    const hdUsr = drw(U, "#/host-drw/pub-sa");
    ok(!hdUsr.includes("去算力池页配置") && !hdUsr.includes("Alice ×2"), "普通用户主机抽屉绝不泄露成员权重或锚定池名");
    // 3. 删除算力池确认浮层提示锚定的公共固定机，且账号页「分配主机」对 all_users 主机标示全组成员并禁用单人取消
    const pdDel = run(A, '(() => { popToggle("pl-del", "p1"); return poolDrawer("p1"); })()');
    has(pdDel, "当前锚定了本池权重；删除后将自动解除锚定，本机沿用删除前生效的池权重，均分时清除旧本机权重");
    const accSecHtml = run(A, '(() => { popToggle("acc-hosts", "alice"); POP.sel = new Set(["pub-sa"]); const u = {name: "alice", role: "user", person: "Alice", hosts: ["pub-sa"], projects: [], sessions: [], tokens: []}; return accountSections(u, {users: [u], admins: 1, roles: {admin: "管理员", user: "普通用户"}, hosts: [{id: "pub-sa", label: "实验室固定机", standalone: true, all_users: true}, {id: "team", label: "指定成员机", standalone: true}]}); })()');
    has(accSecHtml, '全组成员 · <a href="#/pool/shared">在算力池页修改');
    ok(!accSecHtml.includes('data-achost="team"'));
    has(accSecHtml, "checked disabled");
  });

  ta("overview", "#1260 STANDALONE_META 失效清空、已删池不残留与空权重不回弹", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    S.accounts = [{name: "boss", person: "Boss", role: "admin"}, {name: "alice", person: "Alice", role: "user"}, {name: "bob", person: "Bob", role: "user"}];
    S.pool = {pools: [{id: "p1", host_id: "pool:p1", label: "演示共有池", exclusive: true, members: ["*"], member_weights: {alice: 2}, hosts: ["srv-a"], online: 1, total: 1, gpus: 4, free_gpus: 2, running: 0, queued: 0, queue: {lists: 0, claims: 0, backlog: 0}}]};
    const pubHost = {
      id: "pub-sa", label: "实验室固定机", transport: "ssh", platform_kind: "none", share: "private", standalone: true,
      host_kind: "public", shared_count: 0, owner: null, all_users: true, users: ["*"], weight_pool: "p1", weight_pool_label: "演示共有池",
      member_weights: {alice: 2}, worker_up: true, done: [], log: [],
      caps: {source: "hosts", link: "ssh", ops: ["fetch", "put"], runner: "worker", home: ["local", "pub-sa"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      status: {t: NOW, info: {nproc: 16, gpus: [{i: 0, uuid: "g0", name: "RTX 4090", used: 0, total: 24576, util: 0}], mem: {used: 4, limit: 64}}, running: [], waiting: [], external: [], queues: [], todo: [], overrides: [], voided: []},
    };
    S.hosts = [pubHost, ...(S.hosts || [])];
    const poolCalls = [];
    const mockFetch = async (url, opt) => {
      const body = opt && opt.body ? JSON.parse(opt.body) : null;
      if (url === "api/pools/save" || url === "api/pools/remove") poolCalls.push(url);
      if (url === "api/hosts") return {ok: true, status: 200, json: async () => ({hosts: [{...pubHost, users: ["*"], weight_pool: "p1", weight_pool_label: "演示共有池", member_weights: {alice: 2}}]})};
      if (url === "api/pools/options") return {ok: true, status: 200, json: async () => ({pools: [{id: "p1", label: "演示共有池", hosts: ["srv-a"], members: ["*"], member_weights: {alice: 2}, exclusive: true}], hosts: [{id: "srv-a", label: "srv-a", worker_home: "/root/data1/labmon", pool_id: "p1"}], users: [{name: "alice", person: "Alice"}, {name: "bob", person: "Bob"}]})};
      if (url === "api/pools/save") return {ok: true, status: 200, json: async () => ({msg: "已保存"})};
      if (url === "api/pools/remove") return {ok: true, status: 200, json: async () => ({msg: "已删除"})};
      if (url.startsWith("api/hosts/external/pub-sa")) return {ok: true, status: 200, json: async () => ({host: {...pubHost, users: body?.users || ["*"], weight_pool: null, weight_pool_label: null, member_weights: {}}, msg: "已保存"})};
      return {ok: true, status: 200, json: async () => S};
    };
    const A = mkCtx(ctx.ovSrc, S, {filename: "overview.js", me: ADMIN_ME, live: true, fetch: mockFetch});
    A.RR = RR;
    // 1. 打开主机抽屉加载 STANDALONE_META 后，切到单机页 #/host/pub-sa 触发 standaloneLeave，必须同步清空 byId 与 at
    drw(A, "#/host-drw/pub-sa");
    await new Promise(r => setTimeout(r, 10));
    ok(run(A, 'STANDALONE_META.at > 0 && !!STANDALONE_META.byId["pub-sa"]'), "抽屉加载后 STANDALONE_META 应缓存独立机元数据");
    run(A, 'D.pool.pools = []; D.hosts[0].weight_pool = null; D.hosts[0].weight_pool_label = null; D.hosts[0].all_users = false;');
    const hpAfter = page(A, "#/host/pub-sa");
    clean(hpAfter, "#1260 删池后单机页不残留旧 STANDALONE_META");
    ok(run(A, 'STANDALONE_META.at === 0 && Object.keys(STANDALONE_META.byId).length === 0 && standaloneMetaOf("pub-sa") === null'), "离开抽屉切到单机页后 STANDALONE_META 必须清空 byId 与 at");
    ok(!hpAfter.includes("权重同步自") && !hpAfter.includes("开放给全员"), "单机页不得读已失效的旧 STANDALONE_META 残留已删池或旧全组成员");
    // 2. poolAct("save") 与 poolAct("delgo") 均须使 STANDALONE_META 失效清空 byId
    run(A, 'D.pool.pools = [{id: "p1", host_id: "pool:p1", label: "演示共有池", exclusive: true, members: ["*"], member_weights: {alice: 2}, hosts: ["srv-a"]}];');
    page(A, "#/pool/edit/p1");
    await new Promise(r => setTimeout(r, 10));
    run(A, 'STANDALONE_META.byId = {"pub-sa": {id: "pub-sa", weight_pool: "p1", member_weights: {alice: 2}}}; STANDALONE_META.at = Date.now();');
    await run(A, 'poolAct("save", {})');
    ok(poolCalls.includes("api/pools/save"), "应提交 api/pools/save");
    ok(run(A, 'STANDALONE_META.at === 0 && Object.keys(STANDALONE_META.byId).length === 0'), "poolAct(save) 后必须清空 STANDALONE_META.byId 与 at");
    page(A, "#/pool/edit/p1");
    await new Promise(r => setTimeout(r, 10));
    run(A, 'STANDALONE_META.byId = {"pub-sa": {id: "pub-sa", weight_pool: "p1", member_weights: {alice: 2}}}; STANDALONE_META.at = Date.now();');
    await run(A, 'poolAct("delgo", {})');
    ok(poolCalls.includes("api/pools/remove"), "应提交 api/pools/remove");
    ok(run(A, 'STANDALONE_META.at === 0 && Object.keys(STANDALONE_META.byId).length === 0'), "poolAct(delgo) 后必须清空 STANDALONE_META.byId 与 at");
    // 3. hostWeightSummary：meta.member_weights = {} 不回弹到旧 h.member_weights；已删池不展示锚定徽标，D.pool 未加载时保留
    ok(run(A, '(() => { const ws = hostWeightSummary({id: "pub-sa", weight_pool: null, member_weights: {alice: 2}}, {weight_pool: null, member_weights: {}}); return ws === "全员均分"; })()'),
      "meta.member_weights 为 {}（恢复均分）时不得回弹到旧 h.member_weights");
    ok(run(A, '(() => { D.pool = {pools: []}; const ws = hostWeightSummary({id: "pub-sa", weight_pool: "p1", weight_pool_label: "演示共有池", member_weights: {alice: 2}}, null); return ws === "本机权重"; })()'),
      "D.pool 已加载且不含该池时不得展示已删池锚定徽标");
    ok(run(A, '(() => { D.pool = null; const ws = hostWeightSummary({id: "pub-sa", weight_pool: "p1", weight_pool_label: "演示共有池", member_weights: {alice: 2}}, null); return ws === "权重同步自 演示共有池"; })()'),
      "D.pool 尚未加载时应保留锚定徽标展示");
  });

  t("host", "Issue #1904：个人机 CPU 软配额口径、无卡 cli_missing 中性态与不重复个人徽章", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const base = JSON.parse(JSON.stringify(OV.hosts[0]));
    const winCpu = {
      ...base,
      id: "pc-win-cpu", label: "Alice 工作机", owner: "alice", host_kind: "personal", standalone: true,
      transport: "agent", platform: null, platform_kind: "none", share: "private", pool_id: null,
      worker_up: true, lease_end: null, renew: null, borrow: null, lw: null, work_disk: null,
      cpu_quota: 2,
      caps: {...base.caps, link: "agent", home: ["local", "pc-win-cpu"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
      status: {
        t: NOW - 5, gpu_procs_ok: false, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
        info: {
          os: "windows", nproc: 4, cpu_quota: 2.0, cpu_quota_src: "config", cpu_ns: null, cpu_used: 3.7,
          mem: {limit: 16.0, used: 7.2, src: "meminfo"},
          gpus: [], gpus_stale: true, gpu_error: "cli_missing",
        },
        room: {ram: 8.8, cpu: 2.0, cpu_cap: 2, gpus: {}},
      },
    };
    const cfsHost = {
      ...base,
      id: "srv-cfs", label: "CFS 容器", owner: null, standalone: false, pool_id: null,
      worker_up: true,
      status: {
        t: NOW - 5, gpu_procs_ok: true, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
        info: {
          os: "linux", nproc: 32, cpu_quota: 2.0, cpu_quota_src: "cfs", cpu_ns: 201382373909614, cpu_used: 1.5,
          mem: {limit: 16.0, used: 4.0, src: "cgroup"}, gpus: [],
        },
        room: {ram: 12.0, cpu: 0.5, cpu_cap: 1, gpus: {}},
      },
    };
    const cgCfgHost = {
      ...base,
      id: "srv-cg-cfg", label: "限额容器", owner: null, standalone: false, pool_id: null,
      worker_up: true,
      status: {
        t: NOW - 5, gpu_procs_ok: true, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
        info: {
          os: "linux", nproc: 32, cpu_quota: 4.0, cpu_quota_src: "config", cpu_ns: 123456789000, cpu_used: 4.0,
          mem: {limit: 16.0, used: 4.0, src: "cgroup"}, gpus: [],
        },
        room: {ram: 12.0, cpu: 0.0, cpu_cap: 4, gpus: {}},
      },
    };
    const sharedPersonal = {
      ...winCpu,
      id: "pc-bob-sh", label: "Bob 共享机", owner: "bob", host_kind: "owner_shared",
      caps: {...winCpu.caps, tenancy: "owner_shared"},
      tags: [{k: "tenancy", text: "个人·共享", tip: "共享个人主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
    };
    S.hosts = [winCpu, cfsHost, cgCfgHost, sharedPersonal];
    const VIEWER = {...ADMIN_ME, name: "viewer", admin: true, account: true, write: true, ops: true};
    const C = accCtx(S, VIEWER, "#/hosts");
    const card = run(C, 'hostCard(D.hosts.find(x => x.id === "pc-win-cpu"), {mode: "hosts"})');
    const row = run(C, 'hostCompactRow(D.hosts.find(x => x.id === "pc-win-cpu"))');
    const nowSec = run(C, 'hostNowSec(D.hosts.find(x => x.id === "pc-win-cpu"))');
    const res = run(C, 'resCard(D.hosts.find(x => x.id === "pc-win-cpu"))');
    const lab = run(C, '(() => { const prev = TLH; TLH = {hs: D.hosts, showHost: true}; try { return cardLab(D.hosts.find(x => x.id === "pc-win-cpu"), null, 0, 20, {L: 120}); } finally { TLH = prev; } })()');

    for (const [nm, html] of [["卡片", card], ["紧凑行", row], ["抽屉", nowSec], ["主机页", res]]) {
      clean(html, `#1904 ${nm}`);
      ok(!html.includes("3.7/2.0") && !html.includes("3.7 / 2.0"), `${nm} 不得再出现 3.7/2.0：${html}`);
      has(html, "配额 2 核", `${nm} 应显示柔和配额说明`);
      ok(!html.includes("上次采样") && !html.includes("显存沿用上次采样"), `${nm} 无卡主机不得出现上次采样/显存沿用`);
      has(html, "GPU 不可用", `${nm} 无卡 cli_missing 应标 GPU 不可用`);
      ok(!html.includes("b-warn"), `${nm} 无卡 cli_missing 不得用告警黄 b-warn`);
    }
    has(card, "3.7/4"); has(row, "3.7/4"); has(nowSec, "3.7 / 4 核"); has(res, "3.7 / 4 核");
    has(card, "未检测到 GPU 监控工具，仅可跑 CPU 任务");
    has(nowSec, "未检测到 GPU 监控工具，仅可跑 CPU 任务");
    has(res, "未检测到 GPU 监控工具，仅可跑 CPU 任务");
    ok(!nowSec.includes("上限 2 核"), "抽屉已显示配额 2 核时不应再重复上限 2 核");
    has(lab, "3.7 / 4 核"); ok(!lab.includes("3.7 / 2.0"), "时间线 CPU 行悬停不得再出现 3.7 / 2.0");

    // 标题含「个人 · alice」时不再重复绿色「个人」徽章，保留「本机盘」
    has(card, "个人 · alice"); has(row, "个人 · alice");
    ok(!card.includes('data-tag-k="tenancy"'), "他人视角卡片已有「个人 · alice」时不得重复渲染个人徽章");
    ok(!row.includes('data-tag-k="tenancy"'), "他人视角紧凑行已有「个人 · alice」时不得重复渲染个人徽章");
    has(card, ">本机盘</span>"); has(row, ">本机盘</span>");

    // 个人·共享机保留「个人·共享」徽章
    const shCard = run(C, 'hostCard(D.hosts.find(x => x.id === "pc-bob-sh"), {mode: "hosts"})');
    has(shCard, "个人 · bob"); has(shCard, ">个人·共享</span>");

    // 机主本人视角无「个人 · alice」标题徽标，仍保留「个人」徽章
    const SELF = accCtx(S, {...OWNER_ME, name: "alice", admin: false, write: true, hosts: ["pc-win-cpu"]}, "#/hosts");
    const selfCard = run(SELF, 'hostCard(D.hosts.find(x => x.id === "pc-win-cpu"), {mode: "hosts"})');
    ok(!selfCard.includes("个人 · alice"), "机主本人视角无须标「个人 · alice」");
    has(selfCard, ">个人</span>");

    // 容器 cgroup 配额（cfs 或经 apply_cpu_quota 改为 config 但仍有 cpu_ns）仍按 cpu_quota 分母显示
    const cfsCard = run(C, 'hostCard(D.hosts.find(x => x.id === "srv-cfs"), {mode: "hosts"})');
    const cfsNow = run(C, 'hostNowSec(D.hosts.find(x => x.id === "srv-cfs"))');
    has(cfsCard, "1.5/2.0"); ok(!cfsCard.includes("配额 2 核"), "容器 cfs 配额不应显示软配额说明");
    has(cfsNow, "1.5 / 2.0 核");
    const cgCfgCard = run(C, 'hostCard(D.hosts.find(x => x.id === "srv-cg-cfg"), {mode: "hosts"})');
    const cgCfgNow = run(C, 'hostNowSec(D.hosts.find(x => x.id === "srv-cg-cfg"))');
    has(cgCfgCard, "4.0/4.0"); ok(!cgCfgCard.includes("4.0/32") && !cgCfgCard.includes("配额 4 核"), "带 cpu_ns 的 config 配额容器不得误用 nproc");
    has(cgCfgNow, "4.0 / 4.0 核"); ok(!cgCfgNow.includes("4.0 / 32"), "抽屉中带 cpu_ns 的 config 配额容器不得误用 nproc");
  });

  t("overview", "alertsOf：内存闸门滞回区间一致性与个人独立机空载降噪", () => {
    const C = accCtx(JSON.parse(JSON.stringify(OV)), {...ADMIN_ME, name: "viewer", admin: true, account: true, write: true, ops: true}, "#/hosts");
    const mkHost = ({standalone = false, mem = {used: 92, anon: 92, limit: 100}, gateOn = true, running = [], external = [], waiting = []}) => ({
      id: standalone ? "pc-mem-test" : "srv-mem-test",
      label: standalone ? "pc-mem-test" : "srv-mem-test",
      standalone,
      worker_up: true,
      worker_slow: false,
      error: null,
      status_error: null,
      health: {state: "ok"},
      status: {t: NOW - 5, info: {mem, gpus: []}, gate: {on: gateOn, at: 0.9}, running, external, waiting, overrides: []},
    });
    const memMsgs = h => run(C, `alertsOf(${JSON.stringify(h)}).map(a => a.msg)`).filter(m => m.includes("收不回的内存") || m.includes("内存闸门"));

    // 1. 个人独立机空载（无在跑无排队）：高内存与滞回态闸门关闭均不推总览告警，但主机状态与卡片仍保留提示
    const idleHi = mkHost({standalone: true, mem: {used: 92, anon: 92, limit: 100}, gateOn: true});
    const idleHyst = mkHost({standalone: true, mem: {used: 88, anon: 88, limit: 100}, gateOn: true});
    ok(memMsgs(idleHi).length === 0, "standalone 空载 92%+gate.on 不应进总览告警");
    ok(memMsgs(idleHyst).length === 0, "standalone 空载 88%+gate.on 不应进总览告警");
    has(run(C, `hostState(${JSON.stringify(idleHi)}).tip`), "内存闸门已触发", "主机状态仍应保留闸门提示");
    has(run(C, `hostCard(${JSON.stringify(idleHi)}, {mode: "hosts"})`), "color:var(--bad)", "主机卡片仍应保留内存高水位样式");

    // 2. 个人独立机有在跑（running / external）或排队任务（waiting）：90%+ 与滞回区间（88%+gate.on）正常告警
    const runJob = {project: "alpha", name: "j1", t0: NOW - 60};
    const waitJob = {project: "alpha", name: "j2", why: "内存闸门"};
    for (const [tag, extra] of [["running", {running: [runJob]}], ["external", {external: [runJob]}], ["waiting", {waiting: [waitJob]}]]) {
      const m92 = memMsgs(mkHost({standalone: true, mem: {used: 92, anon: 92, limit: 100}, gateOn: true, ...extra}));
      ok(m92.length === 1 && m92[0].includes("已暂停放行，降至 85% 恢复"), `standalone ${tag} 92% 应告警：` + JSON.stringify(m92));
      const m88 = memMsgs(mkHost({standalone: true, mem: {used: 88, anon: 88, limit: 100}, gateOn: true, ...extra}));
      ok(m88.length === 1 && m88[0].includes("已暂停放行，降至 85% 恢复") && !m88[0].includes("90%"), `standalone ${tag} 88% 滞回态应告警且不写 90%：` + JSON.stringify(m88));
    }

    // 3. 非 standalone 主机空载：90%+（开/未开闸门）、88% 滞回保持、85% 恢复、缺 mem 读数兜底
    const srv92Gate = memMsgs(mkHost({standalone: false, mem: {used: 92, anon: 92, limit: 100}, gateOn: true}));
    ok(srv92Gate.length === 1 && srv92Gate[0].includes("已暂停放行，降至 85% 恢复"), "非 standalone 92%+gate.on 文案：" + JSON.stringify(srv92Gate));
    const srv92NoGate = memMsgs(mkHost({standalone: false, mem: {used: 92, anon: 92, limit: 100}, gateOn: false}));
    ok(srv92NoGate.length === 1 && srv92NoGate[0].includes("达到 90%") && !srv92NoGate[0].includes("暂停放行"), "非 standalone 92%+!gate.on 文案：" + JSON.stringify(srv92NoGate));
    const srv88Hyst = memMsgs(mkHost({standalone: false, mem: {used: 88, anon: 88, limit: 100}, gateOn: true}));
    ok(srv88Hyst.length === 1 && srv88Hyst[0].includes("已暂停放行，降至 85% 恢复") && !srv88Hyst[0].includes("90%"), "非 standalone 88% 滞回态：" + JSON.stringify(srv88Hyst));
    ok(memMsgs(mkHost({standalone: false, mem: {used: 85, anon: 85, limit: 100}, gateOn: false})).length === 0, "85% 且闸门打开不应告警");
    const srvNoMem = memMsgs(mkHost({standalone: false, mem: null, gateOn: true}));
    ok(srvNoMem.length === 1 && srvNoMem[0].includes("内存闸门已触发") && !srvNoMem[0].includes("undefined") && !srvNoMem[0].includes("NaN"), "gate.on 但缺 mem 时应兜底提示：" + JSON.stringify(srvNoMem));
  });

}
