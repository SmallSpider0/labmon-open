// 推模式临时主机、个人 Colab 与项目页云盘存储检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, R, ok, t, ta, tips, H, BAD, clean, has, ovSrc, OV, ADMIN_ME, RR, EVN, mkCtx, run, ovCtx, pjCtx, el, app, drw, page} = ctx;

  // 合成服务端响应，逐例指定操作结论，不在 DOM 桩内重算权限。
  const ownerActions = () => structuredClone(J("overview_colab.json").colab_pools[0].actions);
  const manualActions = () => structuredClone(J("overview_colab.json").colab_pools[0].manual_sessions[0].actions);
  const blocked = reason => ({allowed: false, confirm: false, visible: true, reason});

  /* ---------- #213 推模式临时主机与云盘存储 ---------- */
  const OVEPH = J("overview_ephemeral.json"), PJEPH = J("project_ephemeral.json");
  t("overview", "推模式临时主机与个人 Colab（#213、#281）：Colab 徽标、已跑 Xh/24h、云盘低余量标红、个人摘要默认隐藏与开启展示、主机页运行时小条", () => {
    const C = ovCtx(OVEPH, RR);
    ok(run(C, 'hostShort({id: "colab-t4-01", caps: {source: "ephemeral", link: "push"}})') === "临时 colab-t4-01", "hostShort 临时前缀");
    const home = page(C, "#/"); clean(home, "ephemeral #/");
    has(home, ">临时实例</span>");
    ok(!home.includes(">限时计费</span>"), "总览紧凑行对 Colab 仅保留最多 1 个主类标识，不平铺冗余能力胶囊（#833）");
    has(run(C, 'hostCard(D.hosts.find(isEphemeralHost), {mode: "colab"})'), ">限时计费</span>", "卡片模式下仍保留完整「限时计费」能力胶囊");
    has(home, "T4");
    has(home, "TPU v6e-1");
    has(home, "剩 20.5 小时");
    has(home, '<span class="mut">约 1.96 CU/hr</span>', "总览在线临时主机行应直接显示 CU/hr");
    has(home, '<span class="mut">约 2.4 CU/hr</span>', "总览在线 TPU 临时主机行应直接显示 CU/hr");
    has(home, "共跑 0.8h</span> · <span>约 4.82 CU/hr</span>", "总览刚结束临时实例行应直接显示 CU/hr");
    ok(!home.includes('class="card colab-bar"') && !home.includes("<b>我的 Colab</b>"), "从未用过 Colab（无 my_colab）时总览完全隐藏个人摘要");
    has(home, "Google Drive 剩 12.4G");
    has(home, 'style="color:var(--bad);font-weight:600"', "云盘 < 1 GiB 标红");
    has(home, "剩 0.6G");
    // #677：已结束的实例不是主机——主机墙、侧栏、时间线、主机链接里都没有；只在卡片墙下面留「刚结束的临时实例」，主名是规格
    ok(!home.includes("已释放的临时主机"), "总览不应再有「已释放的临时主机」折叠");
    has(home, "刚结束的临时实例（2 个）");
    has(home, '<details class="dfold" data-fold="ephEnd" open>', "有中断任务的记录时折叠默认展开");
    has(home, "<b ", "规格名带悬停"); has(home, "L4 高内存"); has(home, "意外掉线"); has(home, "中断的任务：colab_lost_1");
    has(home, "任务完成并释放（--unassign）");
    has(run(C, 'home({hidden: []})'), "L4 高内存（已关闭）", "最近完成的任务里，已关闭实例的主机列写规格");
    for (const id of ["colab-l4-down", "colab-l4-rel"]) {
      ok(!run(C, `D.hosts.some(h => h.id === ${JSON.stringify(id)})`), `${id} 不应在 hosts 里`);
      ok(!home.includes(`href="#/host/${id}"`), `总览不应再链到已结束实例 ${id} 的主机页`);
      ok(!home.includes(`Colab L4 ${id === "colab-l4-down" ? "离线" : "已释放"}`), `已结束实例 ${id} 的主机名不应作主名出现`);
    }
    ok(!run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-t4-01"))').some(a => a.msg.includes("worker 不在")), "在线临时主机不报 worker 不在");
    const al = run(C, "allAlerts()");
    ok(al.some(a => a.includes("L4 高内存 临时实例") && a.includes("意外掉线")), "中断了任务的已结束实例仍要提示意外掉线");
    ok(!al.some(a => a.includes("labmon worker start")), "已结束实例不提示 labmon worker start");
    ok(al.filter(a => a.includes("临时实例")).length === 1, "正常释放的实例不产生告警");
    // 用过 Colab（快照带 my_colab）时，总览 .hpool-strip 自动纳入 Colab 池紧凑项直达 #/colab，移除分散冗余独立 .colab-bar（#1173）
    const withColab = JSON.parse(JSON.stringify(OVEPH));
    withColab.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: withColab.generated - 120, expire_at: "2026-12-01"};
    const homeC = page(ovCtx(withColab, RR), "#/"); clean(homeC, "ephemeral my_colab #/");
    has(homeC, 'class="hpool-strip"'); has(homeC, 'class="hp-item hp-colab"'); has(homeC, 'href="#/colab"'); has(homeC, "85.5 CU");
    ok(!homeC.includes('class="card colab-bar"'), "总览应移除分散冗余独立 .colab-bar");
    ok(!homeC.includes('class="card strip"'), "总览 Colab 摘要条不应再复用 .strip");
    // 主机页：复用唯一主机卡展示硬件、已跑时长、Drive/本地盘余量、个人付费不计份额说明，隐藏续租/借用/临时指令
    const hp = page(C, "#/host/colab-t4-01"); clean(hp, "ephemeral #/host/colab-t4-01");
    has(hp, "inst-t4-01"); has(hp, "已跑 3.5h / 24h"); has(hp, "约 1.96 CU/hr"); has(hp, "个人付费算力，不计入组内份额");
    ok(!hp.includes("--resume") && !hp.includes("--unassign"), "临时主机在线态卡片不应再显示 --resume / --unassign"); has(hp, ">在跑</span>"); has(hp, "Google Drive"); has(hp, "Colab 本地盘");
    has(hp, "colab_s1"); ok(!hp.includes("旧队列"), "临时主机任务不应标成旧队列");
    has(hp, "临时主机整卡显存");
    ok(!hp.includes("没有对应进程的显存"), "临时主机有运行中任务时显存条应按任务画彩色段，不得误标灰色无对应进程");
    ok(!hp.includes("续租"), "临时主机页不应出现续租");
    ok(!hp.includes("借用详情"), "临时主机页不应出现借用详情");
    ok(!hp.includes("临时指令"), "临时主机页记录卡不应出现临时指令选项卡");
    ok(!hp.includes("接上原来的项目"), "临时主机页不应出现接上卡");
    const hpLow = page(C, "#/host/colab-t4-02"); clean(hpLow, "ephemeral #/host/colab-t4-02");
    has(hpLow, "低于 1 GiB");
    // 旧的主机地址（#677）：已结束实例给一张说明卡，不再渲染主机页（没有曲线、任务表与停止按钮）
    const hpDown = page(C, "#/host/colab-l4-down"); clean(hpDown, "ephemeral #/host/colab-l4-down");
    has(hpDown, "已结束的临时实例"); has(hpDown, "L4 高内存"); has(hpDown, "意外掉线"); has(hpDown, "中断的任务：colab_lost_1");
    ok(!hpDown.includes("关掉的实例开不回来") && !hpDown.includes("不再作为主机显示") && !hpDown.includes("再要卡请重新申请") && !hpDown.includes("ⓘ"), "已结束详情卡应精简冗余文案并移除孤立信息图标");
    has(hpDown, "/content/drive/MyDrive/labmon/proj-a/runs/colab_lost_1"); has(hpDown, 'href="#/colab"');
    ok(!hpDown.includes("<svg class=\"spark\"") && !hpDown.includes("Colab 运行时"), "已结束实例不再渲染主机页");
    const hpRel = page(C, "#/host/colab-l4-rel"); clean(hpRel, "ephemeral #/host/colab-l4-rel");
    has(hpRel, "已结束的临时实例"); has(hpRel, ">已释放</span>"); has(hpRel, "任务完成并释放（--unassign）"); has(hpRel, "共跑 0.8h");
    ok(!hpRel.includes("关掉的实例开不回来") && !hpRel.includes("不再作为主机显示") && !hpRel.includes("再要卡请重新申请") && !hpRel.includes("ⓘ"), "已释放详情卡应精简冗余文案并移除孤立信息图标");
    ok(!hpRel.includes("worker 不在") && !hpRel.includes("b-bad"), "已释放临时实例必须渲染中性「已释放」徽标，不得退化为红色「worker 不在」");
    has(page(C, "#/host/no-such"), "没有这台主机");
    // 任务详情展示产物目录与临时实例来源
    const det = run(C, '(() => { const h = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...h.status.running[0], h}); })()');
    has(det, "产物目录"); has(det, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1"); has(det, "proj-a 的临时主机上报");
    // 恶意字符串在临时主机字段里必须全部转义
    const badSnap = JSON.parse(JSON.stringify(OVEPH));
    const bh = badSnap.hosts.find(h => h.id === "colab-t4-01");
    bh.label = "云" + BAD; bh.instance_id = "id" + BAD; bh.accel = "T4" + BAD;
    bh.storage[0].label = "盘" + BAD; bh.storage[0].path = "/drv/" + BAD;
    bh.status.running[0].artifact_dir = "/art/" + BAD;
    const be = badSnap.ephemeral_ended[0];
    be.spec = "L4" + BAD; be.project = "p" + BAD; be.error = "err" + BAD; be.release_reason = "r" + BAD; be.instance_id = "i" + BAD;
    be.lost_jobs[0].id = "j" + BAD; be.lost_jobs[0].artifact_dir = "/a/" + BAD; be.done[0].name = "n" + BAD;
    const BC = ovCtx(badSnap, RR);
    clean(page(BC, "#/host/colab-l4-down"), "ephemeral evil ended card");
    clean(page(BC, "#/"), "ephemeral evil #/");
    clean(page(BC, "#/host/colab-t4-01"), "ephemeral evil #/host/colab-t4-01");
  });
  t("overview", "#695/#740 推模式单任务临时实例用量口径：独占整台/整卡直报，小值写 <0.1，基本没用 GPU 直说并展示滑窗", () => {
    // 1) 正常 GPU 训练任务：用量口径写整台容器、整卡；GPU 活动写所用卡近 10 分钟、1 小时
    const C0 = ovCtx(OVEPH, RR);
    const d0 = run(C0, '(() => { const h = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...h.status.running[0], h}); })()');
    has(d0, "这一路独自在这台实例上跑"); has(d0, "所用卡近 10 分钟平均 86.0%、近 1 小时 84.0%"); ok(!d0.includes("基本没用 GPU"), "运行期平均 85% 不该说没用 GPU");
    // 2) 低 GPU 利用率 I/O 任务（平均 0.2%、0.02 核）：小值写 <0.1，GPU 活动直说「这一路基本没用 GPU」
    const S = JSON.parse(JSON.stringify(OVEPH));
    const h = S.hosts.find(x => x.id === "colab-t4-01"), st = h.status, g = st.info.gpus[0];
    g.used = 337.0; g.free = g.total - 337.0; g.util = 0.0;
    st.info.cpu_used = 0.02; st.info.mem.used = 3.0; st.info.mem.anon = 3.0;
    st.gpu_busy[g.uuid] = {now: 0.0, m10: 0.3, h1: 0.2, cov: 1800};
    st.running[0].use = {t: S.generated - 12, nproc: null, ram: 3.0, ram_peak: 3.1, vram: 337.0, vram_peak: 337.0, cores: 0.02, util_mean: 0.2};
    const C = ovCtx(S, RR), hp = page(C, "#/host/colab-t4-01"); clean(hp, "ephemeral low-gpu #/host/colab-t4-01");
    has(hp, "&lt;0.1", "小于 0.1 核应写 <0.1");
    const gs = run(C, '(() => { const hh = D.hosts.find(x => x.id === "colab-t4-01"); return gpuSegs(hh, hh.status.info.gpus[0]).segs; })()');
    ok(gs.length === 1 && gs[0].label === "colab_s1", "单任务显存条画单任务名：" + JSON.stringify(gs));
    const d = run(C, '(() => { const hh = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...hh.status.running[0], h: hh}); })()');
    has(d, "这一路独自在这台实例上跑");
    has(d, "这一路基本没用 GPU：运行期平均 0.2%，峰值显存 0.3 GiB");
    has(d, "近 10 分钟内用过 GPU");
  });
  ta("overview", "#288/#395 我的 Colab 在线实例聚合、近期使用情况图表与心跳单向远程停机 UI", async () => {
    const S = JSON.parse(JSON.stringify(OVEPH));
    for (const h of S.hosts.filter(h => h.kind === "colab" || h.id === "colab-t4-01")) h.personal_pool = "colab:alice";
    S.colab_pools = [{pool_id: "colab:alice", owner: "alice", is_owner: true, actions: ownerActions(), members: ["alice"], label: "Alice", balance: 85.5, rate: 1.96}];
    const usage7 = structuredClone(S.ephemeral_usage);
    const usage30 = {
      ...structuredClone(usage7),
      days: 30, total_gpu_hours: 14.5, total_cu: 28.4, unrated_hours: 1.5,
      jobs_done: 7, jobs_failed: 2, jobs_running: 1, total_hours: 15.5,
      daily: Array.from({length: 30}, (_, i) => ({
        date: `2026-11-${String((i % 28) + 1).padStart(2, "0")}`,
        label: `11-${String((i % 28) + 1).padStart(2, "0")}`,
        gpu_hours: i === 29 ? 2.5 : (i % 6 === 0 ? 1.0 : 0.0),
        cu: i === 29 ? 4.9 : (i % 6 === 0 ? 1.96 : 0.0),
        unrated_hours: i === 5 ? 1.5 : 0.0,
        jobs: i === 29 ? 2 : (i % 6 === 0 ? 1 : 0),
      })),
    };
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => structuredClone(meUser)};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(usage7)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => structuredClone(usage30)};
      if (u === "api/ephemeral/colab-t4-01/stop") {
        return {ok: true, status: 200, json: async () => ({ok: true, host_id: "colab-t4-01", want_stop: true, stop_by: "alice", stop_at: S.generated, msg: "已下发停止指令"})};
      }
      if (u === "api/ephemeral/cleanup") {
        const rem = body?.host_id ? [body.host_id] : ["colab-l4-down", "colab-l4-rel"];
        return {ok: true, status: 200, json: async () => ({ok: true, removed: rem, projects: ["proj-a"], skipped_online: ["colab-t4-01"], msg: "已清理临时主机记录"})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(S)};
    };
    const meUser = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "public", entry_name: "公网",
                    own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"],
                    colab: {balance: 85.5, rate: 1.96, active: 1}};
    const A = mkCtx(ovSrc, S, {hash: "#/colab", filename: "overview.js", path: "/pfx/", fetch: fakeFetch, me: meUser});
    A.RR = RR;
    page(A, "#/colab");
    await new Promise(r => setTimeout(r, 0));
    const meHtml = el(A, "view").innerHTML;
    clean(meHtml, "#288/#395/#1173 Colab 独立页与实例操作");
    has(meHtml, 'class="card pool-card colab-pool-card"', "Colab 页应复刻最新版 .card.pool-card");
    has(meHtml, "Colab T4 #1");
    has(meHtml, "85.5 CU");
    ok(!meHtml.includes("google-colab-cli 无头接入"), "Colab 页不应再显示 google-colab-cli 无头接入命令块");
    ok(!meHtml.includes("data-colabproj"), "不应再有 Colab 接入项目下拉");
    ok(!meHtml.includes("api/client/ephemeral.py"), "不应再在 Colab 页放 labmon_ephemeral.py 下载按钮");
    has(meHtml, 'data-ephstop="open" data-host="colab-t4-01" data-where="colab"');
    await run(A, 'ephStopAct("open", {host:"colab-t4-01", where:"colab"})');
    has(el(A, "view").innerHTML, "确认停止");
    ok(!calls.some(([u]) => u.endsWith("/stop")), "手工释卡首击不得停机");
    // 让后续概览轮询与替换后的实例保持一致。
    S.hosts.find(h => h.id === "colab-t4-01").instance_id = "i-new";
    run(A, 'D.hosts.find(h => h.id === "colab-t4-01").instance_id = "i-new"');
    await run(A, 'ephStopAct("go", {host:"colab-t4-01", where:"colab"})');
    ok(!calls.some(([u]) => u.endsWith("/stop")), "旧确认不能停止同名新实例");
    await run(A, 'ephStopAct("open", {host:"colab-t4-01", where:"colab"})');
    await run(A, 'ephStopAct("go", {host:"colab-t4-01", where:"colab"})');
    ok(calls.some(([u, b]) => u.endsWith("/stop") && b.instance_id === "i-new"), "须带已确认的实例编号");
    ok(calls.filter(([u]) => u.endsWith("/stop")).length === 1, "手工释卡确认后只发一次");
    run(A, 'D.hosts.find(h => h.id === "colab-t4-01").want_stop = false');
    calls.length = 0;
    // 主机详情页：有写权限在线 Colab 实例显示停止按钮，二次确认后调用 POST api/ephemeral/colab-t4-01/stop 并切换为等待生效禁用态
    const hp = page(A, "#/host/colab-t4-01");
    clean(hp, "#288 主机页停止按钮");
    has(hp, "停止实例");
    run(A, `ephStopAct("open", {host: "colab-t4-01", where: "host"});`);
    has(el(A, "view").innerHTML, "确认停止");
    has(el(A, "view").innerHTML, "优雅终止并等待保存检查点");
    ok(!el(A, "view").innerHTML.includes("SIGTERM") && !el(A, "view").innerHTML.includes("--grace") && !el(A, "view").innerHTML.includes("unassign()"), "停止弹窗不应暴露 SIGTERM/--grace/unassign()");
    await run(A, `ephStopAct("go", {host: "colab-t4-01", where: "host"})`);
    ok(calls.some(([u]) => u === "api/ephemeral/colab-t4-01/stop"), "应调用 POST api/ephemeral/colab-t4-01/stop");
    has(el(A, "view").innerHTML, "已下发停止，30 秒内生效");
    // 已结束实例不显示停止按钮，旧主机地址的说明卡里能清除；清除经二次确认调用 POST api/ephemeral/cleanup（#366、#677）
    const hpDown = page(A, "#/host/colab-l4-down");
    ok(!hpDown.includes('data-ephstop="open"'), "已结束 Colab 实例不应显示停止按钮");
    has(hpDown, 'data-ephclean="open"');
    run(A, `ephCleanAct("open", {host: "colab-l4-down", where: "host"});`);
    has(el(A, "view").innerHTML, "确认清除");
    has(el(A, "view").innerHTML, "保留 30 天用量历史");
    ok(!el(A, "view").innerHTML.includes("usage.jsonl"), "清理弹窗不应暴露底层文件名 usage.jsonl");
    await run(A, `ephCleanAct("go", {host: "colab-l4-down", where: "host"})`);
    ok(calls.some(([u, b]) => u === "api/ephemeral/cleanup" && b?.host_id === "colab-l4-down"), "应调用 POST api/ephemeral/cleanup 清理单台");
    ok(!run(A, 'D.ephemeral_ended.some(e => e.id === "colab-l4-down")'), "清除后应立即从刚结束的记录里移除");
    // 总览「刚结束的临时实例」打开清除确认框时，重绘后折叠块必须保持展开（#366 Codex P2；剩下的已释放记录本身不会让它默认展开）
    page(A, "#/");
    ok(!el(A, "view").innerHTML.includes('data-fold="ephEnd" open'), "只剩已释放记录时折叠默认收起");
    run(A, `ephCleanAct("open", {host: "colab-l4-rel", where: "home"});`);
    has(el(A, "view").innerHTML, '<details class="dfold" data-fold="ephEnd" open>');
    has(el(A, "view").innerHTML, "确认清除");
    const roUser = {...meUser, write: false, own: []};
    const R = mkCtx(ovSrc, JSON.parse(JSON.stringify(OVEPH)), {hash: "#/host/colab-t4-01", filename: "overview.js", me: roUser});
    ok(!page(R, "#/host/colab-t4-01").includes('data-ephstop="open"'), "无项目写权限用户不应显示停止按钮");
    ok(!page(R, "#/host/colab-l4-rel").includes('data-ephclean="open"'), "无项目写权限用户不应显示清理按钮");
  });
  ta("overview", "#364 #468 poll 仅 D.my_colab 变化触发重绘并同步 ME.colab，去掉手动开关后按实际数据自动展示", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    let nextSnap = JSON.parse(JSON.stringify(S0));
    let savedColab = {...S0.my_colab};
    const meUser = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网",
                    own: [], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(nextSnap)};
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(S0.ephemeral_usage)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => ({...structuredClone(S0.ephemeral_usage), days: 30, total_gpu_hours: 12.0})};
      if (u === "api/ephemeral/colab") {
        savedColab = {...savedColab, ...body};
        if (savedColab.balance != null || savedColab.expire_at) nextSnap.my_colab = {...savedColab}; else delete nextSnap.my_colab;
        return {ok: true, status: 200, json: async () => ({ok: true, colab: {...savedColab}})};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const C = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js", fetch: fakeFetch, me: meUser});
    C.RR = RR;
    has(page(C, "#/"), "85.5 CU");
    // 1) D.generated 不变，仅 D.my_colab 更新（模拟 labmon colab sync）：poll() 必须触发重绘并同步 ME.colab
    nextSnap.my_colab = {...S0.my_colab, balance: 71.2, rate: 2.4, active: 2};
    await run(C, "poll()");
    has(el(C, "view").innerHTML, "71.2 CU");
    ok(run(C, "ME.colab.balance") === 71.2 && run(C, "ME.colab.rate") === 2.4, "poll 应同步更新 ME.colab");
    // 2) 另一端清空个人摘要（D.my_colab 消失）：poll() 自动清空 ME.colab / ACC.me.colab 缓存
    run(C, "ACC.me = {...ME};");
    delete nextSnap.my_colab;
    await run(C, "poll()");
    ok(!el(C, "view").innerHTML.includes('class="card colab-bar"'), "无 my_colab 时总览不应渲染独立 .colab-bar");
    ok(run(C, "ME.colab?.balance === null && ME.colab?.expire_at === null"), "my_colab 消失时应清空 ME.colab 缓存");
    ok(run(C, "ACC.me?.colab?.balance === null && ACC.me?.colab?.expire_at === null"), "my_colab 消失时应清空 ACC.me.colab 缓存");
    // 3) 在「Colab」一级页（含旧路由 #/hosts/colab 重定向）不显示旧开关与冗余文字
    const colabSub = page(C, "#/hosts/colab");
    ok(!colabSub.includes("colab-toggle") && !colabSub.includes("开启总览摘要") && !colabSub.includes("关闭总览摘要"), "Colab 页不应再显示手动开关");
    ok(!colabSub.includes("关闭时总览完全隐藏") && !colabSub.includes("也不替你抢卡"), "Colab 页不应再显示冗余说明文字");
    savedColab = {balance: null, rate: null, active: null, updated: null, expire_at: null};
    await run(C, 'accPost("ephemeral/colab", {expire_at: "2026-12-28"}, "colab", "me", j => { if (j?.colab) { ME = {...ME, colab: j.colab}; D.my_colab = j.colab; } poll(); })');
    ok(run(C, "D.my_colab?.expire_at") === "2026-12-28", "保存到期日后应即时同步 D.my_colab");
    has(page(C, "#/"), 'class="hp-item hp-colab"');
  });
  ta("overview", "#386 全站统一 CU/hr 速率辅助函数与总览「我的 Colab」右侧抽屉（按需加载、共享交互与即时同步）", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.access = {own: ["proj-a", "proj-b"], hosts: [], pools: []};
    S0.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    S0.colab_pools = [{...S0.my_colab, pool_id: "colab:alice", owner: "alice", is_owner: true, actions: ownerActions(), members: ["alice"], label: "Alice"}];
    let savedColab = {...S0.my_colab};
    const calls = [];
    const meUser = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网",
                    own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(S0.ephemeral_usage)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => ({...structuredClone(S0.ephemeral_usage), days: 30, total_gpu_hours: 12.0})};
      if (u === "api/ephemeral/colab") {
        savedColab = {...savedColab, ...body};
        return {ok: true, status: 200, json: async () => ({ok: true, colab: {...savedColab}, msg: "已保存"})};
      }
      if (u === "api/ephemeral/colab-t4-01/stop") {
        const th = S0.hosts.find(x => x.id === "colab-t4-01");
        if (th) th.want_stop = true;
        return {ok: true, status: 200, json: async () => ({ok: true, host_id: "colab-t4-01", want_stop: true, stop_by: "alice", stop_at: S0.generated, msg: "已下发停止指令"})};
      }
      if (u === "api/ephemeral/cleanup") {
        const rem = body?.host_id ? [body.host_id] : ["colab-l4-down", "colab-l4-rel"];
        S0.ephemeral_ended = S0.ephemeral_ended.filter(x => !rem.includes(x.id));
        return {ok: true, status: 200, json: async () => ({ok: true, removed: rem, projects: ["proj-a"], skipped_online: ["colab-t4-01"], msg: "已清理临时主机记录"})};
      }
      const nextSnap = JSON.parse(JSON.stringify(S0));
      nextSnap.my_colab = {...savedColab};
      return {ok: true, status: 200, json: async () => nextSnap};
    };
    const C = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js", fetch: fakeFetch, me: meUser});
    C.RR = RR;
    ok(run(C, 'ephemeralRateText({cu_rate: 1.96})') === "约 1.96 CU/hr", "ephemeralRateText 正常格式化");
    ok(run(C, 'ephemeralRateText({cu_rate: 0})') === "约 0 CU/hr", "ephemeralRateText 0 速率不误判为空");
    ok(run(C, 'ephemeralRateText({})') === "", "ephemeralRateText 缺省返回空串");
    ok(run(C, 'ephemeralRateHtml({cu_rate: 2.4})') === '<span class="mut">约 2.4 CU/hr</span>', "ephemeralRateHtml 正常包裹");
    // #700：到期提醒读服务端批次账最近到期的一批；记账前余额用完（pre_open=false）后不再显示手填日期与补录框
    const lotItems = run(C, 'colabStatItems({balance: 120, next_lot: {cu: 100, exp_date: "2099-01-01", pre: false}, pre_open: false, expire_at: "2000-01-01"}, D.generated).join(" ")');
    ok(lotItems.includes("最近一批约 100 CU 2099-01-01 到期") && !lotItems.includes("已过期"), "到期提醒应按最近一批写，不用手填日期");
    ok(lotItems.includes("90 天到期"), "推算批次的悬停应写明按发放 + 90 天推算");
    ok(!run(C, 'colabStatItems({balance: 5, pre_open: false, expire_at: "2000-01-01"}, D.generated).join(" ")').includes("过期"), "记账前余额用完后手填日期不再提醒");
    ok(run(C, 'colabStatItems({balance: 5, expire_at: "2000-01-01"}, D.generated).join(" ")').includes("已过期"), "还没开始记账时仍按手填日期提醒");
    ok(!run(C, '(() => { const prev = D.colab_pools[0]; D.colab_pools[0] = {...prev, balance: 5, pre_open: false}; CED = null; const h = colabEditDrawer("colab:alice"); CED = null; D.colab_pools[0] = prev; return h; })()').includes('data-cedf="expire_at"'), "记账前余额用完后编辑抽屉不显示手动补录到期日");
    // #775/#1173 复审回归：Colab 一级页头部到期口径与 colabExpireFor / colabStatItems 保持同源（next_lot 优先、pre_open 门控、bad/warn 着色）
    const ctLot = run(C, '(() => { const prev = D.colab_pools[0]; D.colab_pools[0] = {...prev, balance: 120, next_lot: {cu: 100, exp_date: "2000-01-01", pre: false}, pre_open: false, expire_at: "2099-01-01"}; const h = colabPage(); D.colab_pools[0] = prev; return h; })()');
    has(ctLot, "最近一批约 100 CU 已过期", "Colab 池卡应按 next_lot 口径渲染已过期批次");
    has(ctLot, 'class="colab-exp-bad"', "已过期批次应标 bad 告警色");
    const ctPreClosed = run(C, '(() => { const prev = D.colab_pools[0]; D.colab_pools[0] = {...prev, balance: 5, pre_open: false, expire_at: "2000-01-01"}; const h = colabPage(); D.colab_pools[0] = prev; return h; })()');
    ok(!ctPreClosed.includes("已过期"), "pre_open=false 且无 next_lot 时不应展示手填过期日");
    // 总览 .hpool-strip 直达一级页面 #/colab；点击编辑打开 #/colab/edit/<pool_id> 右侧抽屉
    const homeHtml = page(C, "#/");
    has(homeHtml, 'href="#/colab"');
    const colabHtml = page(C, "#/colab");
    clean(colabHtml, "#386/#1173 #/colab page");
    has(colabHtml, "85.5 CU");
    run(C, 'popToggle("menu:colab-pool-more", "colab:alice", {route: location.hash}); render(false);');
    has(el(C, "view").innerHTML, 'data-drw="#/colab/edit/colab%3Aalice"');
    run(C, 'popClose(); render(false);');
    run(C, 'nav("#/colab/edit/colab%3Aalice")');
    await new Promise(r => setTimeout(r, 0));
    ok(run(C, 'DKEY') === "colabedit:colab:alice", "抽屉 DKEY 应为 colabedit:colab:alice");
    ok(el(C, "drw").classList.contains("on"), "打开编辑抽屉后抽屉应展开");
    const drwHtml = el(C, "drwp").innerHTML;
    clean(drwHtml, "#386/#1173 colabEditDrawer");
    has(drwHtml, "编辑 Colab 池");
    has(drwHtml, "Drive");
    ok(!drwHtml.includes("成员与邀请管理"), "池主设置抽屉不应再渲染成员与邀请管理");
    run(C, 'nav("#/colab/edit/colab%3Aalice/members")');
    ok(run(C, 'DKEY') === "colabedit:colab:alice:members", "成员抽屉 DKEY 应为 colabedit:colab:alice:members");
    const memDrwHtml = el(C, "drwp").innerHTML;
    clean(memDrwHtml, "#386/#1426 colabEditDrawer members");
    has(memDrwHtml, "成员与邀请管理");
    run(C, "closeDrw()");
    ok(run(C, "DKEY") === null && !el(C, "drw").classList.contains("on"), "closeDrw 应关闭编辑抽屉");
  });
  ta("overview", "#453 服务器子页顶栏选项卡去重、Colab PC 宽屏卡片化与独立主机/Colab 就地右侧详情抽屉", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const pubExt = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(pubExt, {
      id: "ext-pub-1", label: "公共固定机-1", standalone: true, transport: "agent", worker_up: true, error: null,
      owner: null, platform: null, platform_kind: "none", lw: null, lease_end: null, borrow: null,
      caps: {...OV.hosts[0].caps, link: "agent", home: ["local", "ext-pub-1"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      status: {
        ...pubExt.status,
        running: [{name: "secret-job", project: "", other: true, t0: S.generated - 300, gpus: [pubExt.status.info.gpus[0].uuid]}],
        waiting: [{name: "other-wait", project: "", other: true}],
      },
    });
    const ownExt = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ownExt, {
      id: "ext-own-1", label: "我的本机-1", standalone: true, transport: "ssh", worker_up: true, error: null,
      owner: "alice", platform: null, platform_kind: "other", lease_end: S.generated + 7200,
      caps: {...OV.hosts[0].caps, link: "ssh", home: ["local", "ext-own-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
    });
    const colabLive = {
      id: "colab-t4-live", label: "Colab T4 在线", ephemeral: true, kind: "colab", accel: "T4", cu_rate: 1.96,
      instance_id: "inst-453", project: "proj-a", started_at: S.generated - 3600, worker_up: true, error: null,
      caps: {source: "ephemeral", link: "push", ops: ["stop"], runner: "external", home: ["ephemeral", "colab-t4-live"], disk_scan: "none", claim: false, lifetime: "ttl", deadline: true, billing: "hourly", platform_ops: "none", tenancy: "ephemeral", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "临时实例", tip: "个人付费临时实例"}, {k: "lifetime", text: "限时计费", tip: "按时计费"}, {k: "disk", text: "临时盘", tip: "实例结束清空"}, {k: "link", text: "推模式", tip: "推模式心跳"}],
      storage: [{kind: "cloud", label: "Google Drive", path: "/content/drive", total_gb: 15, avail_gb: 10.5}],
      status: {
        t: S.generated - 10,
        info: {gpus: [{i: 0, uuid: "GPU-453", name: "Tesla T4", used: 4096, total: 15360, util: 62}], nproc: 2, cpu_quota: 2, cpu_used: 0.8, mem: {used: 3.2, limit: 12.7}},
        running: [{name: "train-453", project: "proj-a", t0: S.generated - 1200, gpus: ["GPU-453"]}],
        external: [],
        waiting: [],
      },
    };
    S.hosts.push(pubExt, ownExt, colabLive);
    S.my_colab = {balance: 66.5, rate: 1.96, active: 1, expire_at: "2026-12-31"};
    const usageResp = {
      days: 7, total_gpu_hours: 4.5, total_cu: 8.8, unrated_hours: 0, jobs_done: 3, jobs_failed: 0, jobs_running: 1, total_hours: 4.5,
      daily: [{date: "2026-11-26", label: "11-26", gpu_hours: 1.5, cu: 2.9, unrated_hours: 0, jobs: 1}, {date: "2026-11-27", label: "11-27", gpu_hours: 3.0, cu: 5.9, unrated_hours: 0, jobs: 2}],
      specs: [{spec: "T4", accel: "T4", hours: 4.5, gpu_hours: 4.5, cu: 8.8, unrated_hours: 0, jobs_done: 3, jobs_failed: 0, jobs_running: 1, online: 1,
               projects: [{id: "proj-a", hours: 4.5, gpu_hours: 4.5, cu: 8.8, unrated_hours: 0, jobs: 4}], last_active: S.generated - 10}],
    };
    let hostMetaCalls = 0;
    const mkFetch = (isAdm) => async u => {
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, json: async () => structuredClone(usageResp)};
      if (u === "api/hosts") { hostMetaCalls++; return {ok: true, status: 200, json: async () => ({hosts: [{id: "ext-pub-1", standalone: true, users: isAdm ? ["alice", "bob"] : undefined}, {id: "ext-own-1", standalone: true, ssh: "u@h.test", port: 2222}]})}; }
      if (u === "api/users") return {ok: true, status: 200, json: async () => ({users: [], people: [], roles: {}})};
      if (u === "api/me") return {ok: true, status: 200, json: async () => isAdm ? {...ADMIN_ME, colab: S.my_colab} : {name: "alice", role: "user", account: true, admin: false, write: true, own: ["proj-a"], colab: S.my_colab}};
      return {ok: true, status: 200, json: async () => structuredClone(S)};
    };
    // 1. 统一「主机」页顶栏选项卡（#/hosts*）与独立「共享盘（#/disk）」「人员与账号（#/people）」页无跨页 ftabs（#775）
    const Adm = mkCtx(ovSrc, S, {hash: "#/hosts/scm", filename: "overview.js", path: "/pfx/", fetch: mkFetch(true), me: ADMIN_ME});
    page(Adm, "#/hosts/scm");
    const topScm = el(Adm, "top").innerHTML;
    has(topScm, 'class="ftabs"'); has(topScm, ">全部<"); has(topScm, ">平台服务器<"); has(topScm, ">独立主机<");
    ok(!topScm.includes(">Colab<"), "#1173 主机页子标签应精简为 3 个，Colab 迁至侧边栏一级核心区");
    ok(!topScm.includes('data-drw="#/ext/new"'), "平台服务器子标签顶栏应隐藏 + 接入主机");
    page(Adm, "#/colab");
    ok(!el(Adm, "top").innerHTML.includes('data-drw="#/ext/new"'), "Colab 一级页顶栏应隐藏 + 接入主机");
    for (const r of ["#/hosts", "#/hosts/custom"]) {
      page(Adm, r);
      has(el(Adm, "top").innerHTML, 'data-drw="#/ext/new"', `${r} 顶栏应显示 + 接入主机`);
    }
    ok(!topScm.includes(">共享盘<") && !topScm.includes(">人员与账号<"), "主机页顶栏不应混入共享盘或人员选项卡");
    for (const [r, t] of [["#/disk", "存储"], ["#/people", "人员与账号"]]) {
      page(Adm, r);
      const tp = el(Adm, "top").innerHTML;
      if (r === "#/disk") {
        // 有 Colab 池时共享盘顶栏仅展示同页存储域选项卡（平台共享盘 | Google Drive），绝不混入主机/人员跨页选项卡
        ok(!tp.includes(">主机<") && !tp.includes(">人员与账号<"), "#/disk 顶栏不应展示跨页选项卡");
      } else {
        ok(!tp.includes('class="ftabs"'), `${r} 顶栏不应展示跨页选项卡`);
      }
      has(tp, `<h1>${t}</h1>`);
    }
    // 2. 普通用户无平台服务器且无 Colab 池：进入 #/disk 无 ftabs，进入 #/hosts 选项卡栏自动隐藏「平台服务器」
    const SNoScm = JSON.parse(JSON.stringify(S));
    SNoScm.fleet = {servers: [], mine: [], interval: 600};
    SNoScm.colab_pools = [];
    const SNoCb = JSON.parse(JSON.stringify(SNoScm));
    SNoCb.my_colab = null;
    SNoCb.hosts = (SNoCb.hosts || []).filter(h => !h.ephemeral);
    const UsrNoCb = mkCtx(ovSrc, SNoCb, {
      hash: "#/disk", filename: "overview.js", path: "/pfx/", fetch: mkFetch(false),
      me: {name: "alice", role: "user", account: true, admin: false, write: true, own: ["proj-a"], hosts: [], scopes: ["read", "project"]},
    });
    page(UsrNoCb, "#/disk");
    ok(!el(UsrNoCb, "top").innerHTML.includes('class="ftabs"'), "无 Colab 池的普通用户进入 #/disk 顶栏不应有冗余选项卡");
    const Usr = mkCtx(ovSrc, SNoScm, {
      hash: "#/disk", filename: "overview.js", path: "/pfx/", fetch: mkFetch(false),
      me: {name: "alice", role: "user", account: true, admin: false, write: true, own: ["proj-a"], hosts: [], scopes: ["read", "project"], colab: S.my_colab},
    });
    page(Usr, "#/hosts");
    const usrHostsTop = el(Usr, "top").innerHTML;
    has(usrHostsTop, ">全部<"); has(usrHostsTop, ">独立主机<");
    ok(!usrHostsTop.includes(">Colab<"), "普通用户主机页子标签也不应含 Colab");
    ok(!usrHostsTop.includes(">平台服务器<"), "普通用户名下无平台服务器时选项卡栏应自动隐藏平台服务器");
    // 3. Colab 一级页复刻 .card.pool-card（旧路由 #/hosts/colab 自动重定向至 #/colab）
    page(Usr, "#/hosts/colab");
    await new Promise(r => setTimeout(r, 0));
    const colabPageHtml = el(Usr, "view").innerHTML;
    clean(colabPageHtml, "#453/#1173 Colab 一级页");
    has(colabPageHtml, 'class="card pool-card colab-pool-card"');
    has(colabPageHtml, 'class="pool-ws-grid"');
    has(colabPageHtml, 'class="colab-racks-sec"');
    ok(!colabPageHtml.includes("pool-racks-fold"), "Colab 主卡底部不应再含折叠区");
    ok(!colabPageHtml.includes("colab-drive-strip"), "Colab 主卡底部不应再含独立 Drive 横条");
    // 4. Colab 在线实例就地弹出统一主机抽屉，关闭回原页 #/colab
    run(Usr, 'nav("#/host-drw/colab-t4-live")');
    ok(el(Usr, "drw").classList.contains("on"), "点击 Colab 实例应打开右侧详情抽屉");
    const colabDrw = el(Usr, "drwp").innerHTML;
    clean(colabDrw, "#453 Colab 实例抽屉");
    has(colabDrw, "Colab T4 在线"); has(colabDrw, "T4"); has(colabDrw, "train-453");
    has(colabDrw, 'href="#/host/colab-t4-live"'); has(colabDrw, "打开完整主机页");
    has(colabDrw, 'data-ephstop="open"');
    run(Usr, "closeDrw()");
    ok(Usr.location.hash === "#/colab", "关闭 Colab 实例抽屉应留在 #/colab：" + Usr.location.hash);
    // 5. 独立主机并入总览，点击卡片主体就地弹出统一主机抽屉：管理员可见 users 授权与编辑，普通用户对公共机脱敏且隐藏无权按钮
    page(Adm, "#/");
    await new Promise(r => setTimeout(r, 10));
    has(el(Adm, "view").innerHTML, 'data-go="#/host-drw/ext-pub-1"');
    run(Adm, 'nav("#/host-drw/ext-pub-1")');
    await new Promise(r => setTimeout(r, 10));
    const admHostDrw = el(Adm, "drwp").innerHTML;
    clean(admHostDrw, "#453 管理员独立主机抽屉");
    has(admHostDrw, "公共固定机-1"); has(admHostDrw, "开放给 2 人");
    has(admHostDrw, "#/ext/ext-pub-1");
    has(run(Adm, '(() => { POP = {k: "menu:host-more", id: "ext-pub-1"}; const s = hostDrawer("ext-pub-1"); POP = null; return s; })()'), "打开完整主机页");
    run(Adm, "closeDrw()");
    ok(Adm.location.hash === "#/", "关闭独立主机抽屉应留在 #/：" + Adm.location.hash);
    page(Usr, "#/");
    await new Promise(r => setTimeout(r, 0));
    run(Usr, 'nav("#/host-drw/ext-pub-1")');
    const usrHostDrw = el(Usr, "drwp").innerHTML;
    clean(usrHostDrw, "#453 普通用户公共机抽屉脱敏");
    has(usrHostDrw, "实验室公共机"); has(usrHostDrw, "他人占用");
    ok(!usrHostDrw.includes("bob") && !usrHostDrw.includes("secret-job") && !usrHostDrw.includes("编辑配置"), "普通用户查看公共固定机抽屉不得泄露授权名单、他人任务或编辑按钮");
    run(Usr, "closeDrw()");
    ok(Usr.location.hash === "#/", "普通用户关闭抽屉应留在 #/");
    // 6. Codex P2 回归：在总览底页打开 #/host-drw/<id> 时，standaloneLeave 不得反复清空缓存导致 api/hosts 请求循环
    page(Adm, "#/");
    hostMetaCalls = 0;
    run(Adm, 'nav("#/host-drw/ext-pub-1")');
    await new Promise(r => setTimeout(r, 30));
    ok(hostMetaCalls === 1, `总览底页打开独立主机抽屉 api/hosts 应只请求 1 次，实际 ${hostMetaCalls} 次`);
    has(el(Adm, "drwp").innerHTML, "开放给 2 人");
    run(Adm, "closeDrw()");
    ok(Adm.location.hash === "#/", "从总览打开的抽屉关闭后应留在 #/");
  });
  t("project", "项目页临时主机与云盘存储（#213、#281、#366）：Colab 徽标、已释放与已离线区分、资源卡区隔实验室共享盘与云盘、云盘 < 1 GiB 标红、时间线与明细展示 artifact_dir 及三类告警", () => {
    const C = pjCtx(PJEPH, EVN), h = app(C);
    clean(h, "ephemeral project");
    has(h, "Colab T4 #1"); has(h, ">临时实例</span>");
    has(h, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1");
    has(h, "临时主机 Colab L4 离线（colab-l4-down）失联超时离线");
    // 资源卡：第一台实验室主机（srv-a）仍展示共享盘，临时主机展示云盘与本地盘且 < 1 GiB 标红（4 台默认折叠懒渲染，展开后核对）
    const rc = run(C, 'SS.set("resOpen", true); resourcesCard()'); clean(rc, "ephemeral resourcesCard");
    has(rc, "Google Drive"); has(rc, "Colab 本地盘"); has(rc, "云盘"); has(rc, "余 0.6 GiB");
    has(rc, "84%", "项目页临时主机资源卡应按 hd.busy 展示滑窗平均 GPU 利用率");
    has(rc, 'style="color:var(--bad)">余 0.6 GiB</span>', "云盘低于 1 GiB 标红");
    // 时间线渲染临时车道不报错
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML; clean(tl, "ephemeral timeline");
    has(tl, "colab_s1");
    has(rc, "Colab L4 已释放"); has(rc, "已释放");
    // 恶意字符串在项目页临时主机与 artifact_dir 中必须转义
    const badPj = JSON.parse(JSON.stringify(PJEPH));
    badPj.hosts.find(x => x.id === "colab-t4-01").mounts[0].label = "云" + BAD;
    badPj.jobs.find(j => j.id === "colab_s1").artifact_dir = "/p/" + BAD;
    clean(app(pjCtx(badPj, EVN)), "ephemeral evil project");
  });
  t("project", "#466/#816 临时主机存量缺 host_up 时 hostBands 画中性灰已关机/无实例并留异常结束标，常驻主机仍画红色掉线", () => {
    const pj = JSON.parse(JSON.stringify(PJEPH));
    const hOnline = pj.hosts.find(x => x.id === "colab-t4-01");
    const ev = JSON.parse(JSON.stringify(EVN));
    const downT = hOnline.started_at - 7200;
    ev.events["colab-t4-01"] = [{t: downT, kind: "host_down", host: "colab-t4-01", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：old_job"}];
    ev.events["colab-l4-down"] = [{t: pj.generated - 1800, kind: "host_down", host: "colab-l4-down", msg: "临时主机 Colab L4 离线 心跳超时离线，中断任务：colab_lost_1"}];
    ev.events["srv-a"] = [{t: pj.generated - 3600, kind: "host_down", host: "srv-a", msg: "srv-a 掉线：连不上"}];
    const C = pjCtx(pj, ev);
    app(C);
    const bOn = run(C, 'hostBands("colab-t4-01")');
    ok(bOn.iv.filter(x => x.k === "down").length === 0, "在线临时主机跨实例旧掉线不再画红色掉线区间");
    const offOn = bOn.iv.filter(x => x.k === "ephoff");
    ok(offOn.length === 1 && offOn[0].t0 === downT && offOn[0].t1 === hOnline.started_at, `在线临时主机旧掉线空窗应画中性灰并收口到 started_at (${hOnline.started_at})，实际=${JSON.stringify(offOn)}`);
    ok(bOn.ticks.some(x => x.k === "eph_down" && x.t === downT), "旧实例失联应在 down.t 保留轻量异常结束标");
    // 仍处于离线的临时主机同样画中性灰已关机/无实例到 NOW + 失联标，不拉大红条
    const bDown = run(C, 'hostBands("colab-l4-down")');
    ok(bDown.iv.filter(x => x.k === "down").length === 0, "离线临时主机不拉红色掉线横条");
    const offDown = bDown.iv.filter(x => x.k === "ephoff");
    ok(offDown.length === 1 && offDown[0].t1 === pj.generated && offDown[0].short === "已关机/无实例", "离线临时主机未闭合失联应画中性灰到 NOW");
    ok(bDown.ticks.some(x => x.k === "eph_down" && x.t === pj.generated - 1800), "离线临时主机应在失联时刻留标");
    // 非临时常驻主机不受影响，继续画红色掉线到 NOW
    const bSrv = run(C, 'hostBands("srv-a").iv.filter(x => x.k === "down")');
    ok(bSrv.length === 1 && bSrv[0].t1 === pj.generated && bSrv[0].text.includes("起连不上"), "常驻主机未闭合掉线仍应画到 NOW");
    // 渲染时间线无泄露且不报错
    run(C, "drawTimeline()");
    clean(el(C, "tlbox").innerHTML, "#466/#816 timeline");
  });
  t("project", "#816 临时主机时间线区分同实例掉线恢复、跨实例关机空窗与正常释放关机，gapWhy 不误标掉线或原因未记录", () => {
    const pj = JSON.parse(JSON.stringify(PJEPH));
    const now = pj.generated;
    const ev = JSON.parse(JSON.stringify(EVN));
    // 1) 同实例断线重连（same_inst=true）→ 画红色 down
    // 2) 跨实例失联→新实例上线（same_inst=false）→ 画中性灰 ephoff + eph_down 标
    // 3) 正常释放关机（ephemeral_closed）→ 新实例上线 → 画中性灰 ephoff
    ev.events["colab-t4-01"] = [
      {t: now - 10800, kind: "host_down", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：j1"},
      {t: now - 10200, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", same_inst: true, msg: "临时主机 Colab T4 #1（inst-1）恢复心跳"},
      {t: now - 9000, kind: "host_down", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：j2"},
      {t: now - 6000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-2", same_inst: false, msg: "临时主机 Colab T4 #1（inst-2）新实例上线"},
      {t: now - 4800, kind: "ephemeral_closed", host: "colab-t4-01", ephemeral: true, instance_id: "inst-2", msg: "临时主机 Colab T4 #1（inst-2）已释放关机"},
      {t: now - 3000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-3", same_inst: false, msg: "临时主机 Colab T4 #1（inst-3）新实例上线"},
    ];
    const C = pjCtx(pj, ev);
    app(C);
    const hb = run(C, 'hostBands("colab-t4-01")');
    const downs = hb.iv.filter(x => x.k === "down");
    const offs = hb.iv.filter(x => x.k === "ephoff");
    ok(downs.length === 1 && downs[0].t0 === now - 10800 && downs[0].t1 === now - 10200, "仅同 instance_id 恢复应画红色掉线区间");
    ok(offs.length === 2, "跨实例失联空窗与正常释放关机空窗均应画中性灰已关机/无实例");
    ok(offs[0].t0 === now - 9000 && offs[0].t1 === now - 6000, "跨实例空窗起止应精确匹配 down→up");
    ok(offs[1].t0 === now - 4800 && offs[1].t1 === now - 3000, "正常关机空窗起止应精确匹配 ephemeral_closed→up");
    ok(hb.ticks.filter(x => x.k === "eph_down").length === 1 && hb.ticks.find(x => x.k === "eph_down").t === now - 9000, "跨实例旧实例失联保留轻量异常结束标");
    const whySame = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 10900}, ${now - 10100}, hostBands("colab-t4-01"))`);
    ok(whySame[0]?.short === "掉线", "同实例掉线区间空档归因应为掉线");
    const whyCross = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 9100}, ${now - 5900}, hostBands("colab-t4-01"))`);
    ok(whyCross[0]?.short === "已关机/无实例", "跨实例空窗归因应为已关机/无实例而非掉线");
    const whyClosed = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 4900}, ${now - 2900}, hostBands("colab-t4-01"))`);
    ok(whyClosed[0]?.short === "已关机/无实例", "正常释放关机空窗归因应为已关机/无实例");
    // 4) 升级前存量历史仅有 same_inst=false 的 host_up 无 ephemeral_closed 时，gapWhy 兜底归因「已关机/无实例」
    const evLeg = JSON.parse(JSON.stringify(EVN));
    evLeg.events["colab-t4-01"] = [{t: now - 3000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-4", same_inst: false, msg: "临时主机 Colab T4 #1（inst-4）新实例上线"}];
    const C2 = pjCtx(pj, evLeg);
    app(C2);
    const whyLeg = run(C2, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 5000}, ${now - 2900}, hostBands("colab-t4-01"))`);
    ok(whyLeg[0]?.short === "已关机/无实例", "缺 ephemeral_closed 的存量跨实例空窗应兜底归因已关机/无实例");
    run(C, "drawTimeline()");
    const html = el(C, "tlbox").innerHTML;
    clean(html, "#816 timeline");
    has(html, "已关机/无实例");
  });
  t("overview", "#520 Colab 实例释放后或同步快照过时时弱化历史速率与活跃数并提示重新 labmon colab sync", () => {
    const base = JSON.parse(JSON.stringify(OVEPH));
    const now = base.generated;
    // 仅保留已释放/已离线实例（无在线 Colab）模拟释机后未 sync
    const endedHosts = base.hosts.filter(h => !h.ephemeral || !h.worker_up);
    const snapEnded = {...JSON.parse(JSON.stringify(base)), hosts: endedHosts};
    const tSync = now - 300;
    const tEnd = now - 60;
    snapEnded.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: tSync, expire_at: "2026-12-15", last_ended_at: tEnd, sync_stale: {reason: "ended", age_s: 300}};
    const meStale = {
      name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网",
      own: ["proj-a"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"],
      colab: {...snapEnded.my_colab},
    };
    const C = mkCtx(ovSrc, snapEnded, {hash: "#/", filename: "overview.js", me: meStale});
    C.RR = RR;
    // 1) colabSyncStale 只读服务端 sync_stale（判定在 ephemeral.colab_sync_stale，#676），这里只核文案与无字段时不标
    const rA = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${tSync}, last_ended_at: ${tEnd}, sync_stale: {reason: "ended", age_s: 300}})`);
    ok(rA && rA.stale && rA.reason === "ended" && rA.tip.includes("1.96 CU/hr") && rA.tip.includes("活跃 1 台") && rA.tip.includes("已结束"), "sync_stale.reason=ended 应给释机后未同步的提示");
    const rNo = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${tSync}, last_ended_at: ${tEnd}, sync_stale: null})`);
    ok(rNo === null, "服务端没标过时（sync_stale 为空）页面不自行判过时");
    const rB = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${now - 1800}, sync_stale: {reason: "age", age_s: 1800}})`);
    ok(rB && rB.stale && rB.reason === "age" && rB.tip.includes("已过 30 分钟"), "sync_stale.reason=age 应写距上次同步多久");

    // 2) 总览 .hpool-strip 与 #/colab 过时态：保留余额，隐藏过时速率并提示刷新
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#520 home stale");
    has(homeHtml, "85.5 CU");
    const subHtml = page(C, "#/colab");
    clean(subHtml, "#520 colab stale");
    has(subHtml, "数据已过时 · 运行 <code>labmon colab sync</code> 刷新");
    has(subHtml, "85.5 CU · 已过时");
    ok(!subHtml.includes("1.96/h"), "过时态不应展示过期速率");

    // 3) 重新 labmon colab sync 归零后立即恢复正常展示
    const freshColab = {balance: 82.0, rate: 0, active: 0, updated: now, expire_at: "2026-12-15", last_ended_at: tEnd};
    run(C, `D.my_colab = ${JSON.stringify(freshColab)}; ME = {...ME, colab: ${JSON.stringify(freshColab)}}; ACC.me = {...ME};`);
    const colabOk = page(C, "#/colab");
    clean(colabOk, "#520 colab recovered");
    has(colabOk, "82.0 CU");
    ok(!colabOk.includes("数据已过时"), "归零同步后不应再提示数据已过时");

    const subOk = page(C, "#/hosts/colab");
    clean(subOk, "#520 colab recovered redirect");
    has(subOk, "82.0 CU");
    ok(!subOk.includes("数据已过时"), "归零同步后重定向到 #/colab 也不应再提示数据已过时");
  });

  t("overview", "#561 临时主机 24h 参考释放屏障、时间线图例与悬停文案（工作台 + 项目页）", () => {
    const snap561 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap561.generated;
    const labHost = snap561.hosts.find(h => !h.ephemeral && !h.pool && h.status?.info?.gpus?.length);
    if (labHost) labHost.lease_end = now + 10 * 3600;
    const C = ovCtx(snap561, RR);
    // 1) common.js 唯一实现 ephemeralTtlEnd / ephemeralUptime 口径验证
    ok(run(C, 'EPHEMERAL_MAX_H === 24 && EPHEMERAL_MAX_S === 86400'), "前端统一 24h 常量");
    const t1 = run(C, 'ephemeralTtlEnd(D.hosts.find(h => h.id === "colab-t4-01"))');
    ok(Math.abs(t1 - (now + 20.5 * 3600)) < 2, "在线临时主机应返回 ttl_end");
    ok(run(C, 'ephemeralTtlEnd(D.ephemeral_ended.find(e => e.id === "colab-l4-down"))') === null, "离线临时主机不返回 ttl_end");
    ok(run(C, 'ephemeralTtlEnd(D.ephemeral_ended.find(e => e.id === "colab-l4-rel"))') === null, "已释放临时主机不返回 ttl_end");
    ok(run(C, `ephemeralTtlEnd({caps: {source: "ephemeral", link: "push"}, ok: true, started_at: ${now - 3600}})` ) === now + 23 * 3600, "缺失 ttl_end 时按 started_at + 24h 回退");
    const upOnline = run(C, `ephemeralUptime(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(upOnline.end === t1 && upOnline.rem > 0 && upOnline.tip.includes("参考 24h 释放时刻") && upOnline.tip.includes("剩余约"), "ephemeralUptime 在线返回 end/rem 与参考释放悬停");
    const upOver = run(C, `ephemeralUptime({caps: {source: "ephemeral", link: "push"}, ok: true, started_at: ${now - 25 * 3600}}, ${now})`);
    ok(upOver.tip.includes("已达 24h 参考上限"), "超过 24h 时悬停说明已达参考上限而非负数");

    // 2) 工作台时间线：统一只画一种到期线（expiryLine / expiryLegend），同时覆盖租期到期与 24h 参考释放
    page(C, "#/");
    run(C, 'ST.set("tlIdle", false); TL.cfg.set("tl", "all"); tlFollow();');
    const ovTl = el(C, "tlbox").innerHTML;
    const ovKey = el(C, "tlkey").innerHTML;
    clean(ovTl, "#561 overview timeline");
    has(ovTl, 'class="tl-expiry"', "工作台时间线应绘制统一到期虚线");
    has(ovTl, "24h 上限", "工作台时间线到期线悬停应含 24h 上限说明");
    has(ovTl, "（剩 ", "工作台时间线到期线悬停应含剩余时长");
    has(ovKey, "到期截止", "工作台时间线图例应展示统一「到期截止」线");
    has(ovTl, "租期到期", "工作台时间线实验室服务器到期线悬停应保留租期到期说明");

    // 3) 项目页时间线：在线临时主机（colab-t4-01）渲染统一到期线，离线/已释放不渲染
    const P = pjCtx(PJEPH, EVN);
    run(P, 'TL.cfg.set("tl", "all"); tlFollow();');
    const pjTl = el(P, "tlbox").innerHTML;
    const pjKey = el(P, "tlkey").innerHTML;
    clean(pjTl, "#561 project timeline");
    has(pjTl, 'class="tl-expiry"', "项目页时间线应绘制统一到期虚线");
    has(pjTl, "临时 colab-t4-01 24h 上限", "项目页时间线悬停应标明在线临时主机 24h 上限");
    ok(!pjTl.includes("临时 colab-l4-down 24h 上限"), "离线临时主机不应绘制到期线");
    ok(!pjTl.includes("临时 colab-l4-rel 24h 上限"), "已释放临时主机不应绘制到期线");
    has(pjKey, "到期截止", "项目页时间线图例应展示统一「到期截止」线");
  });

  t("overview", "#570 推模式临时主机失败热停保修窗口渲染与提前止损", () => {
    const snap570 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap570.generated;
    const hGrace = snap570.hosts.find(h => h.id === "colab-t4-01");
    hGrace.grace_until = now + 720;
    const C = ovCtx(snap570, RR);

    // 1) common.js 唯一实现 ephemeralGrace / hostState 口径
    const stG = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(stG.kind === "grace" && stG.code === "prep" && stG.label === "准备中" && stG.cls === "b-warn", "带有效 grace_until 的在线临时主机应归入准备中琥珀态");
    ok(stG.grace && stG.grace.text.includes("失败保修中") && stG.grace.text.includes("12 分钟"), "保修文案应复用 dur() 展示剩余时长");
    ok(run(C, `ephemeralGrace(D.ephemeral_ended.find(e => e.id === "colab-l4-down"), ${now})`) === null, "离线临时主机不进入保修态");

    // 2) 总览主机卡片与主机详情页：展示失败保修状态且保留停止实例按钮
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#570 home");
    has(homeHtml, ">准备中</span>", "总览主机卡片应展示统一状态词「准备中」");
    has(homeHtml, "失败保修 剩 12 分钟", "总览主机卡片应展示失败保修明细");

    const hostHtml = page(C, "#/host/colab-t4-01");
    clean(hostHtml, "#570 host");
    has(hostHtml, "失败保修中（剩余 12 分钟，可点停止实例提前止损）", "主机详情页顶部卡应温和展示失败保修倒计时");
    has(hostHtml, "停止实例", "保修期内主机详情页应保留停止实例按钮以提前止损");

    // 3) 项目页顶栏与主机卡同样联动
    const pj570 = JSON.parse(JSON.stringify(PJEPH));
    pj570.hosts.find(h => h.id === "colab-t4-01").grace_until = pj570.generated + 600;
    const P = pjCtx(pj570, EVN);
    const pjBody = app(P);
    clean(pjBody, "#570 project");
    has(pjBody, ">准备中</span>", "项目页应展示统一状态词「准备中」");
    has(pjBody, "失败保修中（剩余 10 分钟", "项目页悬停提示应保留失败保修倒计时");
  });

  t("overview", "#576 推模式临时主机 phase 阶段标签与非 running 任务卡片渲染", () => {
    const snap576 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap576.generated;
    const hStage = snap576.hosts.find(h => h.id === "colab-t4-01");
    hStage.phase = "staging";
    hStage.status.running[0].phase = "staging";
    const C = ovCtx(snap576, RR);

    // 1) common.js 唯一实现 ephemeralPhase / ephemeralPhaseBadge / hostState 口径
    const ph = run(C, `ephemeralPhase(D.hosts.find(h => h.id === "colab-t4-01"))`);
    ok(ph && ph.key === "staging" && ph.label === "准备中", "ephemeralPhase 应识别 staging 为「准备中」");
    const stP = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(stP.kind === "phase" && stP.code === "prep" && stP.label === "准备中" && stP.cls === "b-warn", "非 running 阶段在线临时主机应判定为准备中琥珀态");
    const bRun = run(C, `ephemeralPhaseBadge({phase: "running"})`);
    ok(bRun === "", "running 阶段不额外渲染冗余阶段徽标");
    // #786：显式收尾阶段 postprocess 展示为「收尾中」（b-info），主机状态保持「在跑 · 收尾中」
    const phPP = run(C, `ephemeralPhase({phase: "postprocess"})`);
    ok(phPP && phPP.key === "postprocess" && phPP.label === "收尾中" && phPP.badgeCls === "b-info", "ephemeralPhase 应识别 postprocess 为「收尾中」");
    const bPP = run(C, `ephemeralPhaseBadge({phase: "postprocess"})`);
    ok(bPP.includes("收尾中") && bPP.includes("b-info"), `postprocess 应渲染收尾中徽标：${bPP}`);
    const stPP = run(C, `hostState({...D.hosts.find(h => h.id === "colab-t4-01"), phase: "postprocess"}, ${now})`);
    ok(stPP.kind === "phase" && stPP.code === "run" && stPP.label === "在跑" && stPP.detail === "收尾中", `postprocess 主机状态应为在跑·收尾中：${JSON.stringify(stPP)}`);
    // 总览任务表与调度卡共用的 etaOf：准备阶段不拿 worker 推演或估时补一个预计结束（#576 审查）
    const etaRun = run(C, `(() => { const h = D.hosts.find(h => h.id === "colab-t4-01"); return etaOf({...h.status.running[0], phase: "running", h}); })()`);
    ok(etaRun && etaRun.ts > 0, "running 阶段照常有预计结束（对照）");
    const etaStage = run(C, `(() => { const h = D.hosts.find(h => h.id === "colab-t4-01"); return etaOf({...h.status.running[0], h}); })()`);
    ok(etaStage === null, `准备阶段 etaOf 应为空：${JSON.stringify(etaStage)}`);

    // 总览“预计全部跑完”（指标块、任务卡标题、项目表）：准备中的推演车道带 prep（上游契约见 test_overview_plan_lane_marks_prep_through_lite_view），
    // 完成汇总写未知，不拿估时凑一个结束（#576 审查）；对照：没有 prep 时照常写时刻
    const homeCtl = page(C, "#/");
    ok(!homeCtl.includes("临时主机准备中，暂不推演"), "车道没有 prep 时不应写暂不推演（对照）");
    has(homeCtl, "全部跑完", "对照：任务卡标题照常写预计全部跑完");
    hStage.status.plan.lanes[0].prep = true;
    // 占用时间线：准备中的在跑条只画到现在、悬停写阶段（上游契约见 test_overview_timeline_prep_bar_ends_now_with_phase）
    const occRun = snap576.occ["colab-t4-01"].find(x => x.n === "colab_s1");
    Object.assign(occRun, {t1: now, ph: "staging"});
    const CP = ovCtx(snap576, RR);
    ok(run(CP, `occState({st: "run", ph: "staging"})`) === "在跑 · 准备中（暂不推演结束，画到现在）", "准备阶段占用条悬停应写阶段");
    ok(run(CP, `occState({st: "run"})`) === "在跑（预计结束）", "对照：普通在跑条照旧写预计结束");
    const homePrep = page(CP, "#/");
    clean(homePrep, "#576 home prep");
    const kpi = (homePrep.match(/data-hkpi="work"[\s\S]*?<\/div><\/div>/) || [""])[0];
    ok(kpi.includes("临时主机准备中，暂不推演"), `总览指标「运行 / 排队」准备期副标应为暂不推演：${kpi.slice(0, 300)}`);
    const workDrw = drw(CP, "#/kpi/work");
    ok(workDrw.includes("临时主机准备中，暂不推演") && workDrw.includes("预计全部跑完") && workDrw.includes(">—<"), `运行/排队抽屉准备期预计完成应为未知：${workDrw.slice(0, 300)}`);
    has(homePrep, "全部跑完：临时主机准备中，暂不推演", "任务卡标题准备期应写暂不推演");
    const prow = (homePrep.match(/data-go="#\/p\/proj-a"[\s\S]*?<\/tr>/) || [""])[0];
    ok(prow.includes("临时主机准备中，暂不推演"), `项目表“预计全部跑完”准备期应写暂不推演：${prow.slice(0, 300)}`);
    run(CP, 'ST.set("tlIdle", false); TL.cfg.set("tl", "all"); tlFollow();');
    const prepTl = el(CP, "tlbox").innerHTML;
    clean(prepTl, "#576 overview timeline prep");
    has(prepTl, "在跑 · 准备中（暂不推演结束，画到现在）", "总览时间线准备中的在跑条悬停应写阶段");
    const hostPrep = page(CP, "#/host/colab-t4-01");
    has(hostPrep, "全部跑完：临时主机准备中，暂不推演", "主机页任务卡标题准备期应写暂不推演");

    // 2) 总览主机卡片、主机详情页顶部条与我的 Colab 列表展示阶段标签
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#576 home");
    has(homeHtml, "准备中", "总览主机卡片应展示阶段标签「准备中」");

    const hostHtml = page(C, "#/host/colab-t4-01");
    clean(hostHtml, "#576 host");
    has(hostHtml, "当前阶段：准备中（暂停 noprogress 与 ETA 推演）", "主机详情页顶部条应展示当前阶段与暂停提示");

    const colabHtml = page(C, "#/hosts/colab");
    clean(colabHtml, "#576 colab");
    has(colabHtml, "准备中", "我的 Colab 列表应展示在线实例当前阶段标签");

    // 3) 项目页顶栏、资源区与运行中任务卡片（无 eta_ts / remaining_min 时零 NaN 且展示阶段标签）
    const pj576 = JSON.parse(JSON.stringify(PJEPH));
    const phHost = pj576.hosts.find(h => h.id === "colab-t4-01");
    phHost.phase = "provisioning";
    const phJob = pj576.jobs.find(j => j.id === "colab_s1");
    phJob.phase = "provisioning";
    phJob.eta_ts = null;
    phJob.remaining_min = null;
    phJob.speed = [];
    phJob.eta_source = "阶段：抢卡中（暂不推演 ETA）";
    const P = pjCtx(pj576, EVN);
    const pjBody = app(P);
    clean(pjBody, "#576 project");
    has(pjBody, "抢卡中", "项目页顶栏与任务卡片应展示阶段标签「抢卡中」");
    has(pjBody, "暂不推演 ETA", "非 running 阶段任务卡片应提示暂不推演 ETA 而非渲染 NaN");
    // 4) 准备阶段没有 eta_ts：项目页时间线仍画出从开始到现在的占用条（#576 审查）
    run(P, 'TL.cfg.set("tl", "all"); tlFollow();');
    const phTl = el(P, "tlbox").innerHTML;
    clean(phTl, "#576 project timeline");
    has(phTl, "colab_s1", "准备阶段的在跑任务在时间线上不应消失");
    ok(!/colab_s1[^<]*· 100%/.test(phTl), "准备阶段占用条上不应写成 100%（写阶段）");
    // 5) “到现在”的兜底只给占用条：任务明细“结束 / 预计”列保持未知，不随刷新变成当前时刻（#576 审查）
    const det = run(P, `jobDetailsBody("all", "", "")`);
    const row = (det.match(/<tr id="job-colab_s1"[\s\S]*?<\/tr>/) || [""])[0];
    ok(row, "任务明细应有准备阶段任务这一行");
    const cells = [...row.matchAll(/<td class="r"(?: data-label="[^"]*")?>([^<]*)<\/td>/g)].map(m => m[1]);
    ok(cells[cells.length - 1] === "—", `准备阶段任务的“结束 / 预计”应为 —：${JSON.stringify(cells)}`);
    // 6) 项目级“全部完成”：有临时主机还在准备时完成时刻未知，写明暂不推演，不写“没有未完成的任务”（#576 审查）
    const pjK = JSON.parse(JSON.stringify(pj576));
    pjK.all_done_ts = null;
    const kl = pjK.lanes.find(l => l.host === "colab-t4-01");
    Object.assign(kl, {prep: true, unfinished: Math.max(1, kl.unfinished || 0), eta_ts: null, paused: null});
    const PK = pjCtx(pjK, EVN);
    const kHtml = app(PK);
    clean(kHtml, "#576 project kpis");
    has(kHtml, "临时主机准备中，暂不推演", "项目页“全部完成”指标在准备期应写暂不推演");
    ok(!kHtml.includes("没有未完成的任务"), "准备期不应写“没有未完成的任务”");
  });

  t("overview", "#578/#740 临时主机 --keep-vm 交棒待命渲染（工作台 + 主机页 + 项目页，已删退役 task_progress 分支）", () => {
    const snap578 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap578.generated;
    const hHo = snap578.hosts.find(h => h.id === "colab-t4-02");
    hHo.handover_until = now + 540;
    const C = ovCtx(snap578, RR);

    // 1) common.js 唯一实现 ephemeralHandover / hostState 口径（ephemeralTasksInfo 已在 #740 随第二执行器拆除）
    ok(run(C, 'typeof ephemeralTasksInfo === "undefined" && typeof ephemeralTasksBadge === "undefined"'), "已退役的多任务徽标函数应已删除");
    const stHo = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-02"), ${now})`);
    ok(stHo.kind === "handover" && stHo.code === "idle" && stHo.label === "空闲" && stHo.cls === "b-info", "交棒待命应归入空闲蓝色态");
    ok(stHo.handover && stHo.handover.text.includes("交棒待命中") && stHo.handover.text.includes("9 分钟"), "交棒文案应展示剩余时长");
    ok(run(C, 'hostDot(D.hosts.find(h => h.id === "colab-t4-02"))') === "var(--ok)", "交棒待命期 hostDot 保持绿点不误告警");
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-t4-02"))').length === 0, "交棒待命期不应产生任何掉线或异常告警");
    // 失败保修优先级高于交棒待命
    ok(run(C, `ephemeralHandover({caps: {source: "ephemeral", link: "agent"}, worker_up: true, grace_until: ${now + 300}, handover_until: ${now + 600}}, ${now})`) === null, "失败保修态优先级应高于交棒态");
    ok(run(C, `ephemeralHandover(D.ephemeral_ended.find(e => e.id === "colab-l4-down"), ${now})`) === null, "离线临时主机不进入交棒态");

    // 2) 总览主机卡片展示待交棒状态
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#578 home");
    has(homeHtml, "待交棒", "交棒中临时主机卡片应展示待交棒提示");

    // 3) 主机详情页顶部卡展示交棒状态，并保留停止实例按钮
    const hostHoHtml = page(C, "#/host/colab-t4-02");
    clean(hostHoHtml, "#578 host handover");
    has(hostHoHtml, "交棒待命中（剩余 9 分钟，等待下一条任务接入）", "交棒中临时主机详情页应温和展示交棒提示");
    has(hostHoHtml, "停止实例", "交棒期主机详情页仍应保留停止实例按钮以随时止损");

    // 4) 项目页顶栏与资源卡联动展示待交棒
    const pj578 = JSON.parse(JSON.stringify(PJEPH));
    const pjHo = pj578.hosts.find(h => h.id === "colab-t4-02");
    pjHo.handover_until = pj578.generated + 480;
    const P = pjCtx(pj578, EVN);
    const pjBody = app(P);
    clean(pjBody, "#578 project");
    const top578 = run(P, "topline()");
    has(top578, "交棒待命中（剩余 8 分钟", "项目页顶栏悬停应展示交棒待命倒计时");
    const rc578 = run(P, 'SS.set("resOpen", true); resourcesCard()');
    clean(rc578, "#578 project res");
    has(rc578, "交棒待命中（剩余 8 分钟", "项目页资源卡悬停应展示交棒待命倒计时");
  });

  t("project", "#674 Colab 多任务进项目页时间线：同一实例同时跑的几条分道画、排队的接在后面，已关闭的实例按规格归一行，顶栏不再另列", () => {
    const C = pjCtx(PJEPH, EVN);
    app(C);
    // 规格名唯一入口（common.js，#677）：只读后端给的 spec（ephemeral.spec_of 已去厂商前缀、空白合一、加高内存后缀），旧快照没有时退回 accel
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "colab-x", spec: "L4 高内存", accel: "L4"})') === "L4 高内存", "spec 优先");
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "colab-x", accel: "A100"})') === "A100", "没有 spec 退回 accel");
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "kg-1"})') === "未知规格", "缺规格的写未知规格");
    // 顶栏：在线实例照常列，已关闭的不列；CU/hr 不再另写
    const top = run(C, 'topline().replace(alertBox(D.alerts, SS.get("agal", false), {itemSuffix: pageAlertLogTailBtn}), "")');     // 告警框里照样写离线的那台，不算
    has(top, "Colab T4 #1");
    for (const x of ["Colab L4 离线", "Colab L4 已释放", ">约 1.96 CU/hr<"]) ok(!top.includes(x), "项目页顶栏不应再有：" + x);
    // 时间线：同一实例同时跑 3 条分 3 道、车道名写「并行 3/3」（par=1 时写「同时 3 个」）；排队的那条画在后面
    run(C, 'TL.cfg.set("tl", "all"); tlFollow();');
    const tl = el(C, "tlbox").innerHTML; clean(tl, "#674 timeline");
    const lane = 'D.lanes.find(l => l.id === "ephemeral:colab-t4-01")';
    ok(run(C, `parPack(${lane}, rowJobs(${lane}, "colab-t4-01")).n`) === 3, "同时跑 3 条应分 3 道");
    const ks = run(C, `(() => { const pk = parPack(${lane}, rowJobs(${lane}, "colab-t4-01")); return ["colab_s1", "colab_s2", "colab_s3"].map(id => pk.k.get(parKey({lane: "ephemeral:colab-t4-01", id}))); })()`);
    ok(new Set(ks).size === 3, "同时跑的 3 条应各在一道：" + JSON.stringify(ks));
    has(tl, "并行 3/3", "par=3 的车道名写并行几路，与 worker 并行清单同一口径");
    const noPar = JSON.parse(JSON.stringify(PJEPH));
    noPar.lanes.find(l => l.id === "ephemeral:colab-t4-01").par = 1;
    const NP = pjCtx(noPar, EVN); app(NP);
    run(NP, 'TL.cfg.set("tl", "all"); tlFollow();');
    has(el(NP, "tlbox").innerHTML, "同时 3 个", "par=1 时照旧写同时几个");
    // 宽窗口 all（~183h）下近邻任务会经 tlOverflow 聚合成簇（成员明细保留在悬停里）；缩放回近景后全部还原为独立条
    for (const id of ["colab_s1", "colab_s2", "colab_s3", "colab_s4", "colab_s0"]) has(tl + "\n" + tips(tl), id, "all 视图或其聚合悬停应包含 " + id);
    run(C, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlNear = el(C, "tlbox").innerHTML; clean(tlNear, "#674 near timeline");
    for (const id of ["colab_s1", "colab_s2", "colab_s3", "colab_s4", "colab_s0"]) has(tlNear, `data-id="${id}"`, "近景时间线应独立画出 " + id);
    // 已关闭的两台 L4（离线、已释放）归成一行，不各占一个主机行；任务条悬停写原来的实例
    has(tl, "临时 L4 · 已关闭");
    ok(!tl.includes(">临时 colab-l4-down<") && !tl.includes(">临时 colab-l4-rel<"), "已关闭的实例不应各占一个主机行");
    has(tl, 'data-id="colab_lost_1"'); has(tl, 'data-id="colab_done_1"');
    has(tl, "实例：Colab L4 离线（已关闭）"); has(tl, "实例：Colab L4 已释放（已关闭）");
    ok(run(C, 'EPH_GRP.size') === 1 && run(C, '[...EPH_GRP.values()][0].host.members.length') === 2, "两台已关闭的 L4 归成一组");
    // 同规格两台已关闭实例里有同名、时间重叠的任务：分道按「车道 + 任务」认，各占一道，不互相盖住
    const dup = JSON.parse(JSON.stringify(PJEPH));
    const rel = dup.jobs.find(j => j.id === "colab_done_1");
    dup.jobs.push({...rel, lane: "ephemeral:colab-l4-down", status: "failed", start_ts: rel.start_ts + 600, end_ts: rel.end_ts - 600});
    const D2 = pjCtx(dup, EVN); app(D2);
    const dk = run(D2, '(() => { const l = [...EPH_GRP.values()][0].lane, pk = parPack(l, rowJobs(l, l.host)); return [pk.n, pk.k.get(parKey({lane: "ephemeral:colab-l4-rel", id: "colab_done_1"})), pk.k.get(parKey({lane: "ephemeral:colab-l4-down", id: "colab_done_1"}))]; })()');
    ok(dk[0] === 2 && dk[1] !== dk[2], "同名重叠的两条应各占一道：" + JSON.stringify(dk));
    run(D2, 'TL.cfg.set("tl", "all"); tlFollow();');
    const ys = [...el(D2, "tlbox").innerHTML.matchAll(/<g class="jg[^"]*" data-j="colab_done_1">.*?<rect[^>]*?\by="([\d.]+)"/g)].map(m => m[1]);
    ok(ys.length === 2 && ys[0] !== ys[1], "同名的两条应画在不同的道上：" + JSON.stringify(ys));
    // 运行中卡：同一车道同时跑的每一条都列
    const rc = run(C, "runningCard()"); clean(rc, "#674 runningCard");
    for (const id of ["colab_s1", "colab_s2", "colab_s3"]) has(rc, id, "运行中卡应列出 " + id);
    // 恶意字符串：规格、实例名都转义
    const bad = JSON.parse(JSON.stringify(PJEPH));
    bad.hosts.find(h => h.id === "colab-l4-rel").accel = "L4" + BAD;
    bad.hosts.find(h => h.id === "colab-l4-down").label = "离" + BAD;
    const B = pjCtx(bad, EVN); clean(app(B), "#674 evil project");
    run(B, 'TL.cfg.set("tl", "all"); tlFollow();'); clean(el(B, "tlbox").innerHTML, "#674 evil timeline");
  });

  t("overview", "#736 U3b Q17：Colab 页与抽屉「Google Drive」存储块（full / labmon_only 口径、回收站提示、走势图、脱敏分布与共源组件）", () => {
    const now = OVEPH.generated;
    const mkColabMe = drive => ({
      ...ADMIN_ME,
      own: ["proj-a", "proj-b"],
      colab: {balance: 62.5, rate: 1.96, active: 1, updated: now - 120, drive},
    });
    const mkCtxColab = drive => {
      const S = JSON.parse(JSON.stringify(OVEPH));
      S.my_colab = {balance: 62.5, rate: 1.96, active: 1, updated: now - 120, drive};
      const C = mkCtx(ovSrc, S, {hash: "#/hosts/colab", filename: "overview.js", me: mkColabMe(drive)});
      C.RR = RR;
      run(C, "ACC.at.me = 1; ACC.me = ME; ACC.colabUsageLoad = true;");
      return C;
    };

    // 1. 无 drive 数据空态（#/colab 展示轻量未同步摘要，#/disk/drive 展示完整空态引导）
    const C0 = mkCtxColab(null);
    const h0 = page(C0, "#/colab");
    clean(h0, "#736 drive 空态（Colab 摘要）");
    has(h0, "Google Drive");
    has(h0, "尚未同步 Google Drive 空间");
    const h0Drive = page(C0, "#/disk/drive");
    clean(h0Drive, "#736 drive 空态（共享盘）");
    has(h0Drive, "尚未同步 Google Drive 空间数据");
    has(h0Drive, "--scan-drive");

    // 2. 仅 about 额度（无 scan、有回收站可清理）
    const C1 = mkCtxColab({remote: "gdrive", total_gb: 100.0, used_gb: 88.0, trash_gb: 9.5, free_gb: 12.0, at: now - 180});
    const h1 = page(C1, "#/disk/drive");
    clean(h1, "#736 drive 仅 about");
    has(h1, "88.0<small> / 100 GiB</small>");
    has(h1, "78.5 GiB", "活跃占用应为 used - trash");
    has(h1, "回收站占用 <b>9.5 GiB</b>");
    has(h1, "labmon colab sync --scan-drive");

    // 3. full 口径：含 projects / shared / other_drive / trashed + 30 天走势折线图 + 回收站提示
    const driveFull = {
      remote: "gdrive",
      total_gb: 100.0,
      used_gb: 68.4,
      trash_gb: 6.2,
      free_gb: 31.6,
      at: now - 90,
      scan: {
        at: now - 600,
        scope: "full",
        projects: {"proj-a": 24.5, "proj-b": 11.2, "proj-hidden": 4.0},
        shared: {datasets: 8.0, weights: 4.5, envs: 0.0, cache: 1.2, "tmp-transfer": 0.3},
        other_drive_gb: 8.5,
        trashed_gb: 6.2,
      },
      history: [
        {t: now - 7 * 86400, used_gb: 42.0, trash_gb: 2.0, free_gb: 58.0, total_gb: 100.0},
        {t: now - 3 * 86400, used_gb: 55.5, trash_gb: 4.0, free_gb: 44.5, total_gb: 100.0},
        {t: now - 90, used_gb: 68.4, trash_gb: 6.2, free_gb: 31.6, total_gb: 100.0},
      ],
    };
    const C2 = mkCtxColab(driveFull);
    const h2 = page(C2, "#/disk/drive");
    clean(h2, "#736 drive full 共享盘页");
    has(h2, 'data-storage-card="card"', "应复用唯一 storageOverviewCard 组件");
    has(h2, 'data-storage-trend="1"', "应展示近 30 天容量走势折线图");
    has(h2, "42.0 GiB → <b>68.4 GiB</b>");
    has(h2, "回收站占用 <b>6.2 GiB</b>");
    has(h2, 'href="#/p/proj-a"', "可见项目应渲染项目链接");
    has(h2, "<b>proj-hidden</b>", "不可见项目不渲染无效链接但保留纯文本");
    ok(!h2.includes('href="#/p/proj-hidden"'), "不可见项目不应加项目链接");
    has(h2, "共享数据集（datasets）");
    has(h2, "共享权重（weights）");
    has(h2, "Drive 其他文件");
    const tblPos = h2.indexOf("storage-bktbl");
    ok(tblPos > 0 && h2.slice(Math.max(0, tblPos - 120), tblPos).includes('class="scroll"'), "Drive 分布表必须包裹在 .scroll 内");

    // 4. labmon_only 降级口径：反推 Drive 其他 + 历史不足 2 点攒数据中
    const driveDegraded = {
      remote: "gdrive",
      total_gb: 100.0,
      used_gb: 60.0,
      trash_gb: 1.0,
      free_gb: 40.0,
      at: now - 60,
      scan: {
        at: now - 300,
        scope: "labmon_only",
        projects: {"proj-a": 15.0},
        shared: {datasets: 5.0, weights: 0.0, envs: 0.0, cache: 0.0, "tmp-transfer": 0.0},
        other_drive_gb: null,
        trashed_gb: 1.0,
      },
      history: [{t: now - 60, used_gb: 60.0, trash_gb: 1.0, free_gb: 40.0, total_gb: 100.0}],
    };
    const C3 = mkCtxColab(driveDegraded);
    const h3 = page(C3, "#/disk/drive");
    clean(h3, "#736 drive labmon_only");
    has(h3, "39.0 GiB", "other_drive_gb 为 null 时应按 live - labmonSum = 59 - 20 = 39 GiB 反推");
    has(h3, "labmon colab sync --scan-drive");
    has(h3, "攒数据中", "历史不足 2 点应展示攒数据中");

    // 5. 实时额度与缓存分布存在漂移时，已用百分比严格对齐最新 used/total
    const driveGrow = {
      remote: "gdrive", total_gb: 100.0, used_gb: 90.0, trash_gb: 0.0, free_gb: 10.0, at: now - 30,
      scan: {at: now - 1800, scope: "full", projects: {"proj-a": 10.0}, shared: {datasets: 0, weights: 0, envs: 0, cache: 0, "tmp-transfer": 0}, other_drive_gb: 0.0, trashed_gb: 0.0},
    };
    const hGrow = page(mkCtxColab(driveGrow), "#/disk/drive");
    clean(hGrow, "#736 drive 正向漂移");
    has(hGrow, "已用 90%");
    has(hGrow, "80.0 GiB");
    const driveShrink = {
      remote: "gdrive", total_gb: 100.0, used_gb: 30.0, trash_gb: 0.0, free_gb: 70.0, at: now - 30,
      scan: {at: now - 1800, scope: "full", projects: {"proj-a": 40.0}, shared: {datasets: 0, weights: 0, envs: 0, cache: 0, "tmp-transfer": 0}, other_drive_gb: 20.0, trashed_gb: 0.0},
    };
    const hShrink = page(mkCtxColab(driveShrink), "#/disk/drive");
    clean(hShrink, "#736 drive 负向漂移");
    has(hShrink, "已用 30%");
    ok(!hShrink.includes("空间紧张"), "已用 30% 不应触发空间紧张");

    // 6. 恶意字符串转义（remote、projects key）
    const driveEvil = JSON.parse(JSON.stringify(driveFull));
    driveEvil.remote = "gd" + BAD;
    driveEvil.scan.projects["p" + BAD] = 3.2;
    const CE = mkCtxColab(driveEvil);
    clean(page(CE, "#/disk/drive"), "#736 drive evil 共享盘页");
  });

  ta("overview", "#1173 统一 Colab 独立页（#/colab）：真实后端契约、单人/3人多人池、#1167趋势单成员过滤、真实字节Drive与离池残留、编辑抽屉脏字段/订阅校验、抢卡状态机与纯文本尾日志", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const calls = [];
    let pendingLog;
    let logResp = {ok: true, text: "epoch 1/10 <img src=x onerror=alert(1)>\nepoch 2/10 loss=0.31", lines: 2, online: true, source: "live", truncated: false};
    const fakeFetch = async (u, o) => {
      ok(!u.split("?")[0].includes("colab%3A"), "所有 Colab 池接口路径绝不可把 colab: 编码为 colab%3A：" + u);
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u.startsWith("api/queue/log?")) {
        const data = pendingLog || structuredClone(logResp);
        return {ok: true, status: 200, json: async () => data};
      }
      if (u === "api/hosts/external/candidates") {
        return {ok: true, status: 200, json: async () => ({candidates: [{name: "amy", person: "OWNER"}, {name: "bob", person: "PERSON3"}, {name: "carol", person: "CAROL"}]})};
      }
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:boss"])};
      }
      if (/^api\/colab\/pools\/colab:[^/]+\/(config|members\/add|members\/remove|provider\/token|adopt|cards\/release|sync|grab\/(settings|pause|resume|cancel|reconcile|try_now))$/.test(u)) {
        return {ok: true, status: 200, json: async () => ({ok: true, token: u.endsWith("/provider/token") ? "lmcp_demo_once" : undefined, msg: u.endsWith("/sync") ? "已通知本机供给端立即同步余额与会话" : undefined, session_name: u.endsWith("/cards/release") ? body?.session_name : undefined})};
      }
      if (["api/queue/kill", "api/queue/move", "api/queue/rm", "api/ephemeral/colab"].includes(u)) {
        return {ok: true, status: 200, json: async () => ({ok: true})};
      }
      if (u === "overview.json" || u.startsWith("overview.json?")) {
        return {ok: true, status: 200, json: async () => structuredClone(snap)};
      }
      throw new Error("未预期的测试请求 URL：" + u);
    };
    const admMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: admMe});
    C.RR = RR;

    // 1. 侧边栏一级核心区精确顺序：总览 → 主机 → 算力池 → Colab → 共享盘，含红点聚合
    const sideHtml = el(C, "side").innerHTML;
    const navLabels = [...sideHtml.matchAll(/<div class="top1">([\s\S]*?)<\/div>/g)][0][1];
    const iHome = navLabels.indexOf('href="#/"');
    const iHosts = navLabels.indexOf('href="#/hosts"');
    const iPool = navLabels.indexOf('href="#/pool"');
    const iColab = navLabels.indexOf('href="#/colab"');
    const iDisk = navLabels.indexOf('href="#/disk"');
    ok(iHome >= 0 && iHome < iHosts && iHosts < iPool && iPool < iColab && iColab < iDisk,
      `侧栏核心区顺序不符：home=${iHome}, hosts=${iHosts}, pool=${iPool}, colab=${iColab}, disk=${iDisk}`);
    has(navLabels, 'class="ct bad"', "Colab 侧栏入口应聚合异常红点");

    // 2. #/colab 页面渲染：我的池（3 人多人共享池 + 真实字节 Drive）与共享池（单选切换多个共享池）
    const hColab = page(C, "#/colab");
    clean(hColab, "#1173 管理员 #/colab 我的池");
    const hColabShared = page(C, "#/colab/shared");
    clean(hColabShared, "#1173 管理员 #/colab/shared 共享池");
    const hColabCarol = page(C, "#/colab/shared/colab%3Acarol");
    clean(hColabCarol, "#1173 管理员 #/colab/shared/colab:carol");
    const hAllColab = hColab + hColabShared + hColabCarol;
    has(hColab, "多人共享 · 3 人", "应支持任意人数（3 人）多人共享池，不写死 2 人池");
    has(hColabShared, "单人池");
    has(hColab, "⚡ 连跑 4 单", "热卡连跑多单应展示 ⚡ 连跑 N 单徽章");
    has(hColab, "收编", "手工外部会话应提供一键收编入口");
    has(hColab, "自动抢卡已暂停", "仅在异常时浮出 1 条 lanbar 提示条");
    has(hColab, 'data-colab-drive-row="colab:boss"', "Colab 资源水位框内展示紧凑 Drive 行");
    ok(!hColab.includes('data-colab-drive-strip='), "主卡底部不再渲染独立 Drive 横条");
    ok(!hColab.includes('data-cfold="colab-cu:') && !hColab.includes('data-cfold="colab-events:'), "主卡底部不再渲染 CU 或池事件折叠条");
    has(hColab, 'data-drw="#/colab/cu/colab%3Aboss"', "资源水位框 CU 行应直达 CU 独立抽屉");
    has(hColab, 'data-drw="#/colab/drive/colab%3Aboss"', "资源水位框 Drive 行应直达 Drive 独立抽屉");
    const hCuDrw = page(C, "#/colab/cu/colab%3Aboss");
    has(el(C, "drwp").innerHTML, "按人按笔自动拆账明细", "多人共享池 CU 抽屉应展示按人拆账明细表");
    has(el(C, "drwp").innerHTML, 'class="colab-ledger-tbl"', "拆账表必须使用独立 colab-ledger-tbl 防移动端复写共享盘列标签");
    has(el(C, "drwp").innerHTML, 'data-label="分摊 CU"', "拆账表单元格应带 data-label 供窄屏展示真实列名");
    run(C, "closeDrw()");
    // #1725：Drive 独立抽屉（池主视角复用 driveOwnerCard，右上角附前往存储页次入口）
    page(C, "#/colab");
    page(C, "#/colab/drive/colab%3Aboss");
    const hDrvDrw = el(C, "drwp").innerHTML;
    clean(hDrvDrw, "#1725 池主 Drive 侧滑抽屉");
    has(hDrvDrw, "Google Drive 明细", "池主抽屉标题应为 Google Drive 明细");
    has(hDrvDrw, 'data-drive-zone="owner"', "池主 Drive 抽屉直接复用 driveOwnerCard");
    has(hDrvDrw, "检测到已离池成员残留目录", "池主 Drive 抽屉复用离池残留横幅");
    has(hDrvDrw, 'href="#/disk/drive/colab%3Aboss"', "抽屉右上角应提供前往存储页次入口");
    has(hDrvDrw, "前往存储页 →", "抽屉次入口文案应为前往存储页 →");
    ok(!hDrvDrw.includes(">Colab 池 →</a>"), "抽屉内不再重复渲染 Colab 池 → 按钮");
    run(C, "closeDrw()");
    ok(run(C, "location.hash") === "#/colab", "关闭 Drive 抽屉应回到原池页不跳转");
    const hDrvMiss = run(C, 'colabDriveDrawer("colab:missing")');
    has(hDrvMiss, "找不到该 Colab 池", "找不到池时优雅展示空态提示");
    // #1516：唯一 fmtCu / fmtCuFull 智能小额精度与拆账明细汇总一致性
    for (const [expr, want, msg] of [
      ['fmtCu(0)', "0.0", "0 显示 0.0"],
      ['fmtCu(555.12)', "555.1", ">=1 保留 1 位小数"],
      ['fmtCu(0.99999)', "1.0", "进位至 1 时保持 1 位小数"],
      ['fmtCu(0.11)', "0.11", "0.11 保留 2 位"],
      ['fmtCu(0.1)', "0.10", "0.1 保留至少 2 位"],
      ['fmtCu(0.0915)', "0.0915", "0.0915 保留 4 位"],
      ['fmtCu(0.0134)', "0.0134", "0.0134 保留 4 位"],
      ['fmtCu(0.0051)', "0.0051", "0.0051 不可抹为 0.0"],
      ['fmtCu(0.005)', "0.005", "小额去掉无意义尾零"],
      ['fmtCuFull(0.0051)', "0.0051", "悬停完整 4 位精度"],
    ]) ok(run(C, expr) === want, `${msg}: got ${run(C, expr)}`);
    const hMicroCu = run(C, `(() => {
      const micro = {
        pool_id: "colab:micro", label: "Micro", is_owner: false, members: ["boss", "amy"],
        cu_summary: {
          total_cu: 0.0051,
          rows: [
            {id: 1, t0: D.generated - 60, t1: D.generated, kind: "pool_job", user: "amy", project: "p1", job_name: "j1", cu: 0.0017},
            {id: 2, t0: D.generated - 60, t1: D.generated, kind: "pool_idle", user: "amy", project: null, job_name: null, cu: 0.0034},
          ],
        },
      };
      D.colab_pools.push(micro);
      try { return colabCuDrawer("colab:micro"); } finally { D.colab_pools.pop(); }
    })()`);
    has(hMicroCu, "0.0051 CU", "小额 CU 汇总行应保留 4 位精度");
    has(hMicroCu, "0.0017 CU", "小额 CU 明细行不可抹成 0.0");
    has(hMicroCu, "0.0034 CU", "热卡待命小额明细应保留 4 位精度");
    has(hMicroCu, 'data-tip="0.0051 CU"', "汇总行悬停应给出完整 4 位 CU");
    has(hMicroCu, 'data-tip="0.0017 CU"', "明细行悬停应给出完整 4 位 CU");
    has(hAllColab, "热卡待命", "warm_idle 热卡应展示热卡待命");
    ok(!hAllColab.includes('data-hid="colab-l4-idle" data-managed="1"'), "warm_idle 热卡不可提供可点释卡或停单保卡");
    ok(!hAllColab.includes("1 位搭档") && !hAllColab.includes("2 人池"), "绝不可写死 1 位搭档或 2 人池");
    // 验证实时资源水位（与算力池同构，删掉 CU 假进度条）、CU 与 Drive 紧凑行与零底部折叠条
    has(hColab, "实时资源水位");
    has(hColab, 'class="colab-cu-strip');
    ok(!hColab.includes("实时水位与额度"), "已统一为「实时资源水位」");
    const folds = hColab.match(/class="dfold pool-racks-fold/g) || [];
    ok(folds.length === 0, `池卡底部不再保留折叠区，应干净收尾于常驻 Colab 实例，实得 ${folds.length}`);
    has(hColab, 'class="colab-racks-sec"', "Colab 实例区应常驻展开而不使用折叠壳");
    const hDrive1173 = page(C, "#/disk/drive");
    has(hDrive1173, "检测到已离池成员残留目录", "共享盘 Drive 页应识别离池残留目录");
    has(hDrive1173, "28.0 GiB", "应正确将 shared 字节换算为 GiB");
    page(C, "#/colab");
    for (const m of hAllColab.matchAll(/<table\b/g)) {
      ok(hAllColab.slice(Math.max(0, m.index - 120), m.index).includes('class="scroll"'), "#1173 #/colab 中每个 table 必须包裹在 .scroll 内");
    }
    page(C, "#/colab");

    // 2b. 队列与热卡写接口真实契约（受管热卡必须带 managed=1 与 aid 才走 queue/kill；普通临时机走 ephemeral/stop）
    const task = {cpid: "colab:boss", managed: "1", proj: "proj-a", jobs: "colab.txt", job: "exp_hot_4", aid: "att-4"};
    for (const [act, data, url, impact] of [
      ["kill-keep", task, "api/queue/kill", "保留实例"],
      ["release", task, "api/queue/kill", "释放 Colab 实例"],
      ["q-rm", {...task, job: "ablation_seed4", aid: "", jid: "103"}, "api/queue/rm", "取消排队"],
    ]) {
      const count = () => calls.filter(([u]) => u === url).length, prev = count();
      await run(C, `colabPoolAct("${act}", ${JSON.stringify(data)})`);
      ok(count() === prev, act + " 首击不能发请求");
      has(el(C, "view").innerHTML, impact);
      has(el(C, "view").innerHTML, 'data-cp-yes="1"');
      await run(C, `colabPoolAct("${act}", ${JSON.stringify({...data, cpYes: "1"})})`);
      ok(count() === prev + 1, act + " 确认后只发一次");
      const body = calls.filter(([u]) => u === url).at(-1)[1];
      ok(act === "q-rm" ? body.job_id === 103 : body.attempt_id === task.aid, "确认仅对指定任务生效");
      if (act === "release") ok(calls.filter(([u]) => u === url).at(-1)[1].release, "释卡需明确请求释放");
    }
    const killCall = calls.find(([u]) => u === "api/queue/kill");
    ok(killCall && killCall[1].host === "colab:boss:colab.txt" && killCall[1].release === false && killCall[1].jobs === undefined,
      "queue/kill 必须把清单编码进 host=colab:boss:colab.txt 且不传无效 jobs 字段：" + JSON.stringify(killCall));
    await run(C, 'colabPoolAct("q-top", {cpid: "colab:boss", proj: "proj-a", jobs: "colab.txt", job: "ablation_seed4", before: "ablation_seed3"})');
    const mvCall = calls.find(([u]) => u === "api/queue/move");
    ok(mvCall && mvCall[1].from_host === "colab:boss" && mvCall[1].to_host === "colab:boss" && mvCall[1].before === "ablation_seed3" && mvCall[1].to === undefined,
      "queue/move 置顶必须传 from_host/from_jobs/to_host/to_jobs/before：" + JSON.stringify(mvCall));
    await run(C, 'colabPoolAct("adopt", {cpid: "colab:boss", sname: "manual-l4-dev", iid: "inst-man-l4"})');
    ok(calls.some(([u]) => u === "api/colab/pools/colab:boss/adopt"), "adopt 应命中未编码 colab: 前缀的路由");

    // 3. #1167 趋势交互：多人池默认首位「成员占用」，点图例独看单成员、切 7d/30d 保持选中态
    has(hColab, 'data-ch-tab="usage"', "多人池应提供成员占用 Tab");
    has(hColab, 'data-ch-focus="amy"', "多人池成员占用应提供可点击成员图例按钮");
    run(C, 'colabHistAct("focus", "colab:boss", "amy")');
    const hFocus = el(C, "view").innerHTML;
    clean(hFocus, "#1173 成员独看");
    has(hFocus, 'data-ch-focus=""', "选中单成员后应出现「全部」恢复按钮");
    has(hFocus, 'class="ph-leg-btn on"', "选中成员图例应高亮 .on");
    has(hFocus, 'class="ph-leg-btn dim"', "其余成员图例应淡显 .dim");
    run(C, 'colabHistAct("range", "colab:boss", "7d")');
    ok(run(C, 'COLAB_HIST_UI["colab:boss"].focus === "amy"'), "切换 7d 时间窗应保持成员选中态");
    run(C, 'colabHistAct("range", "colab:boss", "30d")');
    ok(run(C, 'COLAB_HIST_UI["colab:boss"].focus === "amy"'), "切换 30d 时间窗应保持成员选中态");
    run(C, 'colabHistAct("tab", "colab:boss", "cu")');
    clean(el(C, "view").innerHTML, "#1173 切 CU 消耗 Tab");
    run(C, 'colabHistAct("tab", "colab:boss", "gpu")');
    clean(el(C, "view").innerHTML, "#1173 切 GPU Tab");
    run(C, 'colabHistAct("tab", "colab:boss", "vram")');
    clean(el(C, "view").innerHTML, "#1173 切 显存 Tab");

    // 4. 「编辑 Colab 池」与「成员与邀请」抽屉：真实启动命令、configured 令牌轮换、搜索全选并集保留既有成员、订阅半填校验与脏字段提交
    run(C, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#1173 编辑 Colab 池抽屉");
    has(hEdit, "编辑 Colab 池");
    ok(!hEdit.includes("成员与邀请管理"), "池主设置抽屉不应包含成员与邀请管理");
    has(hEdit, "labmon colab host run --pool colab:boss", "供给端启动命令须为真实 CLI 命令 labmon colab host run --pool");
    ok(!hEdit.includes("colab provider run"), "严禁出现不存在的 labmon colab provider run 命令");
    has(hEdit, "轮换供给端令牌", "configured=true 时按钮应为轮换供给端令牌");
    has(hEdit, "Ultra 2000 CU", "订阅预设应包含 Ultra 2000 CU");
    has(hEdit, "90 天滚存", "订阅有效期模式应含 90 天滚存选项");
    has(hEdit, "按月重置", "订阅有效期模式应含按月重置选项");
    ok(hEdit.indexOf("按月重置") < hEdit.indexOf("90 天滚存"), "默认有效期模式按月重置应排在分段开关首位");
    ok(run(C, 'CED.form.sub_expiry_mode === "90d"'), "显式配置 expiry_mode=90d 时编辑抽屉应回显 90d");
    ok(run(C, '(() => { const prevCed = CED; const bp = colabPoolsList().find(x => x.pool_id === "colab:boss"); const prevSub = bp.subscription; bp.subscription = null; CED = null; const hNull = colabEditDrawer("colab:boss"); const mNull = CED?.form?.sub_expiry_mode; bp.subscription = {grant_day: 15, monthly_cu: 500}; CED = null; colabEditDrawer("colab:boss"); const mLeg = CED?.form?.sub_expiry_mode; bp.subscription = prevSub; CED = prevCed; return mNull === "monthly" && mLeg === "monthly" && hNull.includes(\'data-ced="sub-expiry-mode" data-v="monthly"\') && hNull.includes(\'aria-checked="true" class="on" data-ced="sub-expiry-mode" data-v="monthly"\'); })()'),
      "未配置订阅或历史缺省 expiry_mode 时应默认选中按月重置（monthly）");
    ok(!hEdit.includes("<select"), "设置抽屉不得使用原生 select");
    ok(run(C, 'CED.form.require_drive_sync === true && CED.form.expire_at === ""'),
      "effective_require_drive_sync=true 应真实勾选；无手填 expire_at 时保持空串不塞时间戳");
    // 订阅只填一半时应拦截报错且保留草稿不清空
    run(C, 'CED.form.sub_grant_day = "15"; CED.form.sub_monthly_cu = ""; colabEditAct("save")');
    ok(run(C, 'Boolean(CED.err && CED.err.includes("同时填写"))'), "订阅只填发放日不填月赠额应拦截报错");
    ok(run(C, 'CED.form.sub_grant_day === "15"'), "校验报错后应保留表单草稿");
    // 点选 Ultra 2000 CU 预设自动填入 monthly_cu=2000 与 expiry_mode="monthly"
    run(C, 'colabEditAct("sub-preset", {cu: "2000", expiryMode: "monthly"})');
    ok(run(C, 'CED.form.sub_monthly_cu === "2000" && CED.form.sub_expiry_mode === "monthly"'),
      "Ultra 2000 CU 预设应同时填入 2000 与按月重置");
    // 切回 90d 并测非法发放日拦截
    run(C, 'colabEditAct("sub-expiry-mode", {v: "90d"})');
    ok(run(C, 'CED.form.sub_expiry_mode === "90d"'), "分段开关应能切回 90d");
    run(C, 'CED.form.sub_grant_day = "35"; CED.form.sub_monthly_cu = "500"; colabEditAct("save")');
    ok(run(C, 'Boolean(CED.err && CED.err.includes("1–31"))'), "非法发放日 35 应拦截报错");
    // 切到按月重置且仅填发放日允许提交订阅（不强求填 monthly_cu）
    run(C, 'colabEditAct("sub-expiry-mode", {v: "monthly"}); CED.form.sub_grant_day = "15"; CED.form.sub_monthly_cu = ""');
    await run(C, 'colabEditAct("save")');
    const subCall = calls.find(([u, b]) => u === "api/ephemeral/colab" && b?.subscription);
    ok(subCall && subCall[1].subscription.expiry_mode === "monthly" && subCall[1].subscription.monthly_cu === null,
      "按月重置允许仅填 grant_day 并透传 expiry_mode=monthly：" + JSON.stringify(subCall));
    // 恢复订阅并改并发上限 + 显式取消 Drive 同步 -> 仅提交实际修改的脏字段
    run(C, 'CED.form.sub_grant_day = "15"; CED.form.sub_monthly_cu = "500"; CED.form.sub_expiry_mode = "90d"; CED.form.max_concurrent = "4"; CED.form.require_drive_sync = false');
    await run(C, 'colabEditAct("save")');
    const cfgCall = calls.find(([u]) => u === "api/colab/pools/colab:boss/config");
    ok(cfgCall && cfgCall[1].max_concurrent === 4 && cfgCall[1].require_drive_sync === false && Object.keys(cfgCall[1]).length === 2,
      "编辑保存应仅提交实际修改的脏字段（含显式关闭 require_drive_sync）：" + JSON.stringify(cfgCall));
    // 确认按月重置批次文案显示「重置」而非「到期」
    const monthlyLots = run(C, 'colabLotsHtml({lots: [{cu: 1500, exp: 1893456000, exp_date: "2030-01-01", pre: false, sub: true, grant_date: "2029-12-01", expiry_mode: "monthly"}], showSingle: true}, 1892592000)');
    has(monthlyLots, "2030-01-01 重置", "按月重置批次应显示重置而非到期");
    const monthlyTip = run(C, 'colabExpireInfo(null, 1892592000, {cu: 1500, exp: 1893456000, exp_date: "2030-01-01", pre: false, sub: true, grant_date: "2029-12-01", expiry_mode: "monthly"}).text');
    has(monthlyTip, "2030-01-01 重置", "按月重置到期提醒应显示重置而非到期");
    // 临近零点重置（剩 12 小时）应按服务端 lot.exp 算为 days=0（红色今日重置），与 colabLotsHtml 一致
    const monthlyZeroExp = run(C, 'colabExpireInfo(null, 1893412800, {cu: 1500, exp: 1893456000, exp_date: "2030-01-01", pre: false, sub: true, grant_date: "2029-12-01", expiry_mode: "monthly"})');
    ok(monthlyZeroExp.level === "bad" && monthlyZeroExp.text.includes("今日重置"),
      "按月重置临近零点应按 lot.exp 显示红色今日重置：" + JSON.stringify(monthlyZeroExp));
    // 令牌轮换应走 rotate（读 configured=true）
    for (const [act, action] of [["tok-issue", "rotate"], ["tok-revoke", "revoke"]]) {
      await run(C, `colabEditAct("${act}")`);
      const sent = () => calls.filter(([u, b]) => u.endsWith("/provider/token") && b?.action === action).length;
      ok(!sent(), "令牌操作不得直接提交");
      has(el(C, "drwp").innerHTML, "旧令牌");
      await run(C, `colabEditAct("${act}", {cpYes:"1"})`);
      ok(sent() === 1, "确认后才可轮换或撤销");
    }
    // 切到独立「成员与邀请」抽屉：多选邀请选择器、移出确认弹窗、筛选全选并集与发送邀请
    run(C, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 15));
    const hMem = el(C, "drwp").innerHTML;
    clean(hMem, "#1173/#1426 成员与邀请抽屉");
    has(hMem, 'data-upick="colab_members"', "成员抽屉应复用多选成员选择器");
    has(hMem, "成员与邀请管理");
    await run(C, 'colabEditAct("remove-member", {u: "bob"})');
    has(el(C, "drwp").innerHTML, "立即取消其在本池的排队任务、停止在跑任务", "移除成员警示应说明真实取消/停止后果");
    has(el(C, "drwp").innerHTML, "确认将 bob 移出本池");
    ok(!calls.some(([u]) => u.endsWith("/members/remove")), "移出成员首击只提示影响");
    run(C, 'popClose()');
    run(C, 'CED.inviteDraft = ["dave"]; CED.pickQ = "carol"; colabEditUserPick("all", "")');
    ok(run(C, 'CED.inviteDraft.includes("dave") && CED.inviteDraft.includes("carol") && !CED.activeMembers.includes("carol")'),
      "筛选状态下全选必须与既有邀请草稿取并集，且不直接塞入正式成员");
    await run(C, 'colabEditAct("send-invites")');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/members/add" && b?.user === "carol"), "发送邀请应调用 /members/add 邀请 carol");
    await run(C, 'colabEditAct("remove-member", {u: "bob"})');
    await run(C, 'colabEditAct("remove-member", {u: "bob", cpYes: "1"})');
    ok(calls.filter(([u, b]) => u.endsWith("/members/remove") && b.user === "bob").length === 1, "确认后移出指定成员");
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/provider/token" && b?.action === "rotate"),
      "configured=true 时点击令牌按钮应发 rotate");

    // 5. 抢卡恢复抽屉 + 全站统一尾日志抽屉（纯文本 textContent 写入 + 离线 online=false 契约 + copyText）
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hGrab = el(C, "drwp").innerHTML;
    clean(hGrab, "#1173 抢卡恢复抽屉");
    has(hGrab, "已自动暂停");
    has(hGrab, 'data-cgrab="resume"');
    for (const action of ["pause", "cancel"]) {
      const url = "api/colab/pools/colab:boss/grab/" + action;
      await run(C, `colabGrabAct("${action}", "cg-trip-1")`);
      has(el(C, "drwp").innerHTML, 'data-cp-yes="1"');
      ok(!calls.some(([u]) => u === url), "首次点击不能改变抢卡状态");
      await run(C, `colabGrabAct("${action}", "cg-trip-1", "1")`);
      ok(calls.filter(([u,b]) => u === url && b.id === "cg-trip-1").length === 1, "确认后才改变抢卡状态");
    }

    run(C, 'nav(logTailOpenHash({project: "proj-a", host: "colab:boss", jobs: "colab.txt", job: "exp_hot_4", attempt_id: "att-4"}))');
    await new Promise(r => setTimeout(r, 20));
    ok(run(C, 'document.getElementById("logtail-pre")?.textContent?.includes("step=120/500 loss=0.412")'),
      "尾日志离线夹具应通过 textContent 写入 #logtail-pre");
    run(C, 'delete D._queue_logs; logTailRefreshWork();');
    await new Promise(r => setTimeout(r, 20));
    const preTxt = run(C, 'document.getElementById("logtail-pre")?.textContent || ""');
    ok(preTxt.includes("epoch 1/10 <img src=x onerror=alert(1)>"), "尾日志纯文本应经 textContent 完整保留且不执行 HTML");
    ok(!el(C, "drwp").innerHTML.includes("<img src=x"), "尾日志容器绝不可注入未转义 HTML 标签");
    ok(calls.some(([u]) => u.startsWith("api/queue/log?") && u.includes("attempt_id=att-4")), "尾日志抽屉应按 attempt_id 请求 /api/queue/log");
    // 验证关闭自动滚底时刷新日志保留原 scrollTop
    run(C, 'WLT.autoScroll = false; const pre = document.getElementById("logtail-pre"); if (pre) pre.scrollTop = 42;');
    await run(C, 'logTailRefreshWork()');
    ok(run(C, 'document.getElementById("logtail-pre")?.scrollTop === 42'), "关闭自动滚底后刷新应保留原 scrollTop 位置");
    // 验证 copyText 可用且不抛 ReferenceError
    ok(typeof run(C, 'typeof copyText') === "string" && run(C, 'typeof copyText') === "function", "common.js 应提供全局 copyText");
    // 验证后端真实离线契约 online=false + offline_notice
    logResp = {ok: true, text: "last line before stop", lines: 1, online: false, source: "sqlite_cache", offline_notice: "实例已释放，当前展示最后保留的日志末尾", artifact_dir: "labmon/colab-pools/boss/users/amy/proj-a/runs/exp_hot_4"};
    await run(C, 'logTailRefreshWork()');
    const hLogOff = el(C, "drwp").innerHTML;
    clean(hLogOff, "#1173 尾日志离线态");
    has(hLogOff, "实例已释放，当前展示最后保留的日志末尾", "online=false 时应展示后端 offline_notice");

    let finishOld;
    pendingLog = new Promise(resolve => { finishOld = resolve; });
    const firstRefresh = run(C, 'logTailRefreshWork()');
    pendingLog = null;
    await run(C, 'logTailRefreshWork()');
    finishOld({ok: true, text: "旧日志"});
    await firstRefresh;
    ok(run(C, 'WLT.data.text === "last line before stop"'), "刷新乱序不得覆盖新日志");
    pendingLog = new Promise(resolve => { finishOld = resolve; });
    const lastRefresh = run(C, 'logTailRefreshWork()');
    run(C, 'nav("#/colab")');
    finishOld({ok: true, text: "已关闭"});
    await lastRefresh;
    ok(run(C, 'WLT === null'), "关闭后返回的请求不得复活尾日志抽屉");
    pendingLog = null;

    // 6. 普通用户非池主视角（脱敏校验：看不到池主私密月度订阅、批次与供给端令牌按钮，仅看共享池只读详情）
    const usrSnap = JSON.parse(JSON.stringify(snap));
    usrSnap.colab_pools = usrSnap.colab_pools.map(p => {
      if (p.pool_id !== "colab:boss") return p;
      const cp = {...p, is_owner: false, viewer_role: "member", actions: {}};
      delete cp.subscription; delete cp.lots; delete cp.next_lot; delete cp.pre_open; delete cp.drive;
      if (cp.provider_info) delete cp.provider_info.configured;
      return cp;
    });
    const usrMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const U = mkCtx(ovSrc, usrSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: usrMe});
    U.RR = RR;
    const hUsr = page(U, "#/colab");
    clean(hUsr, "#1173 普通用户 #/colab");
    has(hUsr, 'data-popmenu="colab-pool-more"', "非池主成员池头应经「更多 ▾」收敛低频入口");
    run(U, 'popToggle("menu:colab-pool-more", "colab:boss", {route: location.hash}); render(false);');
    const hUsrMore = el(U, "view").innerHTML;
    has(hUsrMore, "池详情", "非池主成员进入他人共享池「更多 ▾」应显示「池详情」而非「编辑」");
    ok(!hUsrMore.includes("查看机型顺位与近期记录"), "抢卡策略已外提至顶栏，更多菜单不再重复");
    run(U, 'popClose(); render(false);');
    ok(!hUsr.includes("2026-10-05 发放"), "非池主成员视图不得透出池主订阅批次发放日");
    run(U, 'nav("#/colab/edit/colab%3Aboss")');
    const hUsrDrw = el(U, "drwp").innerHTML;
    clean(hUsrDrw, "#1173 普通用户查看共享池详情抽屉");
    ok(!hUsrDrw.includes("生成供给端令牌") && !hUsrDrw.includes("轮换供给端令牌") && !hUsrDrw.includes('data-ced="save"'),
      "非池主成员不得看到供给端令牌管理或保存池配置按钮");
    run(U, 'D.colab_pools = []; colabPruneAccess(); render(false)');
    ok(run(U, 'CED === null && !canOpenDrawer(route())'), "离池后清除编辑草稿，禁止旧路由恢复");
    ok(run(U, '!Object.keys(COLAB_SER).some(k => k.startsWith("colab:boss:"))'), "清除离池趋势缓存");
    ok(run(U, '!logTailVisible({project:"proj-a", host:"colab:boss"})'), "仍有项目权限也不能保留已离池的尾日志");
    ok(run(U, 'logTailHostForJob({}, {id:"colab-push", unsupported:{job_log:"仅推送"}}) === ""'), "推模式不可点尾日志");
  });

  ta("overview", "#1173 Codex P2 #2/#3/#4：非管理员池主任务权限对齐、自动抢卡独立编辑档位与 Drive 实时额度防旧扫描抬高", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const calls = [];
    const specs = snap._colab_host["colab:boss"].accel_specs;
    delete snap._colab_host["colab:boss"];
    let failGrab = true, failMember = false, failSub = false;
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/hosts/external/candidates") return {ok: true, status: 200, json: async () => ({candidates: []})};
      if (u === "api/colab/pools/colab:boss/host") {
        return {
          ok: true, status: 200,
          json: async () => ({
            ok: true, pool_id: "colab:boss", is_owner: true,
          actions: ownerActions(), viewer_role: "owner",
            provider: {online: true, configured: true},
            accel_specs: specs, targets: [{accel: "T4", high_mem: false}],
            grab: {explicit_targets: true, tasks: []},
          }),
        };
      }
      if (u === "api/colab/pools/colab:boss/members") {
        return {
          ok: true, status: 200,
          json: async () => ({
            ok: true, pool_id: "colab:boss", owner: "boss", is_owner: true, read_only: false,
            drive_share_ready: true, drive_scope_level: "full", drive_setup_code: "ok", drive_share_protocol: 1,
            active: [
              {user: "boss", role: "owner", weight: 2.0, google_email: "boss@example.test", drive_share: null},
              {user: "amy", role: "member", weight: 1.0, google_email: "amy@example.test", drive_share: {state: "shared", can_retry: false}},
              {user: "bob", role: "member", weight: 0.5, google_email: "bob@example.test", drive_share: {state: "shared", can_retry: false}},
            ],
            pending: [], revocations: [],
          }),
        };
      }
      if ((failMember && u.endsWith("/members/add") && body.user === "charlie") || (failSub && u === "api/ephemeral/colab")) {
        return {ok:false, status:503, json:async () => ({})};
      }
      if (u.endsWith("/members/add")) {
        return {ok: true, status: 200, json: async () => ({ok: true, invite_id: body.user === "alice" ? 701 : 702, status: "pending"})};
      }
      if (u === "api/colab/pools/colab:boss/config") return {ok: true, status: 200, json: async () => ({ok: true})};
      if (u === "api/colab/pools/colab:boss/grab/settings") {
        if (failGrab) return {ok:false, status:503, json:async () => ({})};
        const ts = body?.targets || [{accel: "T4", high_mem: false}];
        return {ok: true, status: 200, json: async () => ({ok: true, targets: ts})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(snap)};
    };

    // P2 #2：非管理员池主（alice，own=["proj-a"]）查看池中其他成员项目（proj-b）运行/排队任务时，不展示必定 403 的队列/停单/尾日志按钮，本人项目 proj-a 正常展示
    const ownerSnap = JSON.parse(JSON.stringify(snap));
    ownerSnap.colab_pools = [{
      ...snap.colab_pools[0],
      pool_id: "colab:alice", owner: "alice", label: "Alice 共享池", members: ["alice", "bob"], is_owner: true,
      warm_cards: [{
        host_id: "colab-b-hot", instance_id: "i-b1", session_name: "labmon-pool-alice-01",
        accel: "A100", high_mem: true, state: "busy", reuse_count: 2,
        project: "proj-b", jobs_name: "colab.txt", job_name: "bob_run", submitted_by: "bob", attempt_id: "att-b1",
      }],
      waiting: [
        {job_id: 201, project: "proj-b", queue: "colab.txt", name: "bob_wait", user: "bob", status: "queued", state: "wait", locked: false, pool_id: "colab:alice", pool_rank: 1, since: snap.generated - 60},
        {job_id: 202, actions: {move: {allowed: true, visible: true}, remove: {allowed: true, visible: true, confirm: true}}, project: "proj-a", queue: "colab.txt", name: "alice_wait", user: "alice", status: "queued", state: "wait", locked: false, pool_id: "colab:alice", pool_rank: 2, since: snap.generated - 30},
      ],
      waiting_total: 2,
    }];
    const aliceMe = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const A = mkCtx(ovSrc, ownerSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: aliceMe});
    A.RR = RR;
    const hAlice = page(A, "#/colab");
    clean(hAlice, "#1173 P2#2 非管理员池主");
    ok(!hAlice.includes('data-job="bob_run"'), "非管理员池主不得对他人项目运行任务渲染停单保卡/释卡按钮");
    ok(!hAlice.includes('data-job="bob_wait"'), "非管理员池主不得对他人项目排队任务渲染置顶/取消按钮");
    has(hAlice, 'data-cp-act="q-rm" data-cpid="colab:alice" data-proj="proj-a" data-jobs="colab.txt" data-job="alice_wait"', "非管理员池主本人项目排队任务应保留取消按钮");

    const admMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project", "admin"]};
    const B = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: admMe});
    B.RR = RR;
    run(B, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const editHtml = el(B, "drwp").innerHTML;
    has(editHtml, 'data-drw="#/colab/grab/colab%3Aboss">' + run(B, 'icon("zap")') + '去「抢卡策略」调整');
    has(editHtml, '<b>T4</b>');
    ok(!editHtml.includes("colab-gpu-list") && !editHtml.includes('data-cedf="high_mem"'), "设置仅展示顺位");
    run(B, 'nav(DH.colabGrab(CED.pid))');
    await new Promise(r => setTimeout(r, 15));
    const act = (action, id = "") => run(B, `colabGrabAct("${action}", "${id}")`);
    calls.length = 0;
    const grabHtml = el(B, "drwp").innerHTML;
    has(grabHtml, "Colab 抢卡策略 · colab:boss");
    has(grabHtml, "允许机型与默认顺位");
    has(grabHtml, "未勾选的机型不会自动开启");
    has(grabHtml, "# gpu=L4,A100");
    has(grabHtml, "# vram=");
    has(grabHtml, 'class="colab-spec-hd"');
    has(grabHtml, 'class="colab-gpu-rows"');
    ok(!grabHtml.includes("colab-gpu-sel"), "已统一为 .colab-gpu-rows 容器");
    has(grabHtml, "第 1 顺位");
    has(grabHtml, "data-cgrab-sort");
    has(grabHtml, run(B, 'icon("grip")'));
    ok(!grabHtml.includes("is-off"), "单选时拖动手柄不再以 .is-off 隐去");
    ok(!grabHtml.includes("draggable"), "拖拽排序复用 common.js sortBind，不使用原生 draggable");
    ok(!grabHtml.includes("colab-spec-track"), "已彻底去掉容易误解的灰底槽");
    const row = name => el(B, "drwp").innerHTML.split(`data-mk="accel-${name}"`)[1].split('data-mk="accel-')[0];
    has(row("T4"), "~13 GB");
    has(row("T4"), 'type="checkbox" aria-label="T4 高内存"');
    has(row("T4"), "16 GB 显存");
    has(row("T4"), "65 TFLOPS");
    has(row("T4"), '<span class="colab-spec-sep" aria-hidden="true"> · </span><small class="colab-spec-hm">高内存 ~51 GB</small>');
    const ovCss = require("fs").readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCss, ".colab-spec { display: grid; grid-template-columns: minmax(0, 23fr) minmax(0, 26fr) minmax(0, 27fr) minmax(0, 24fr);");
    has(ovCss, ".colab-spec-cell { display: flex; flex-direction: column; gap: 3px; min-width: 0; overflow: hidden; }");
    has(ovCss, ".colab-gpu-hd[data-cgrab-sort] { cursor: grab; touch-action: none;");
    has(ovCss, "@media (pointer: coarse) { .colab-gpu-hd[data-cgrab-sort]");
    has(ovCss, ".colab-gpu-row.sort-lift {");
    has(ovCss, ".colab-gpu-rows .sort-ph {");
    ok(!ovCss.includes(".colab-gpu-hd.is-off"), "已移除低对比 .is-off 旧类");
    has(ovCss, ".colab-gpu-hd.is-disabled {");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.colab-gpu-hd\[data-cgrab-sort\]:hover/.test(ovCss),
      "拖拽把手悬停样式须限定在精确指针媒体查询内");
    has(ovCss, ".colab-gpu-model { order: 2; flex-basis: 100%; padding-left: 0; }");
    has(row("T4"), 'class="colab-sbar is-vram" style="width:16.7%"');
    has(row("T4"), 'class="colab-sbar is-tflops"');
    has(row("T4"), '~1.1–1.8 CU/h');
    has(row("A100"), "40/80 GB 显存");
    has(row("A100"), "312 TFLOPS");
    has(row("G4"), "RTX PRO 6000");
    has(row("G4"), "96 GB 显存");
    has(row("G4"), "width:100.0%");
    has(row("H100"), "~989 TFLOPS");
    has(row("CPU"), "无 GPU");
    has(row("CPU"), "纯 CPU");
    has(row("CPU"), "~0.07–0.24 CU/h");
    ok(!row("CPU").includes("is-vram") && !row("CPU").includes("is-tflops"), "CPU 的显存与算力列只写文字不画柱");
    has(row("v5e1"), "16 GB HBM");
    has(row("v5e1"), "197 TFLOPS");
    has(row("v6e1"), "32 GB HBM");
    has(row("v6e1"), "918 TFLOPS");
    has(row("v6e1"), "~4.1 CU/h");
    has(row("v6e1"), "固定规格");
    has(el(B, "drwp").innerHTML, "高内存仅扩展系统 RAM（不增显存）");
    for (const name of ["L4", "G4", "H100", "v5e1", "v6e1"]) {
      has(row(name), 'data-cgrab="gpu-add" data-tid="' + name + '"');
      has(row(name), "固定高内存");
      ok(!row(name).includes('data-cgrab="gpu-mem"'), name + " 不提供开关");
    }
    await act("gpu-mem", 0);
    has(row("T4"), 'class="colab-spec-cell colab-spec-ram is-high"');
    has(row("T4"), "~51 GB");
    ok(!row("T4").includes("~13 GB"), "切换后不再显示标准容量");
    await act("gpu-mem", 0);
    has(row("T4"), "~13 GB");
    // 未勾选机型同样带高对比 6 点拖动手柄；原位松手不误勾选，向上拖入第 1 位自动勾选并置顶
    has(row("L4"), "data-cgrab-sort");
    has(el(B, "drwp").innerHTML, 'data-cgrab-row data-cgrab-accel="L4" data-mk="accel-L4"');
    has(row("L4"), run(B, 'icon("grip")'));
    const dropGrab = (rowObj, from, to) => run(B, `SORTS.find(x => x.handle === ".colab-gpu-hd[data-cgrab-sort]").drop(${JSON.stringify(rowObj)}, ${from}, ${to})`);
    dropGrab({dataset: {cgrabAccel: "L4"}}, 1, 1);
    ok(run(B, 'CGRAB.cfg.targets.map(t => t.accel).join(",")') === "T4", "未选行原位松手保持未勾选");
    dropGrab({dataset: {cgrabAccel: "L4"}}, 1, 0);
    has(el(B, "drwp").innerHTML, "拖拽左侧手柄或点 ↑↓ 调顺位，未选机型可直接拖入");
    has(row("L4"), "data-cgrab-sort");
    has(row("L4"), "第 1 顺位");
    has(row("T4"), "data-cgrab-sort");
    has(row("T4"), "第 2 顺位");
    has(row("A100"), "data-cgrab-sort");
    // 复原 T4 为第 1、L4 为第 2，保持后续断言基线
    dropGrab({}, 1, 0);
    has(row("T4"), "第 1 顺位");
    has(row("L4"), "第 2 顺位");
    await act("gpu-mem", 1);
    ok(!run(B, 'CGRAB.cfg.targets[1].high_mem'), "固定档位拒绝开关操作");
    await act("gpu-add", "A100");
    has(row("A100"), "第 3 顺位");
    await act("gpu-mem", 2);
    // sortBind 拖拽调序：把第 3 顺位 A100 拖到第 1 位，再拖越界到未选区（to=5）验证不意外取消勾选且收敛到已选末尾
    dropGrab({}, 2, 0);
    has(row("A100"), "第 1 顺位");
    has(row("T4"), "第 2 顺位");
    has(row("L4"), "第 3 顺位");
    dropGrab({}, 0, 5);
    ok(run(B, 'CGRAB.cfg.targets.length') === 3, "已选行拖过未选区边界不取消勾选");
    has(row("T4"), "第 1 顺位");
    has(row("L4"), "第 2 顺位");
    has(row("A100"), "第 3 顺位");
    // 达上限后未选行禁用拖动，且 drop 不允许越限插入
    const fullHtml = run(B, 'colabGrabTargetEditor(Array.from({length: COLAB_GRAB_MAX_TARGETS}, (_, k) => ({accel: "X" + k, high_mem: false})), "", {...CGRAB.data.accel_specs})');
    const fullA100 = fullHtml.split('data-mk="accel-A100"')[1].split('data-mk="accel-')[0];
    ok(!fullA100.includes("data-cgrab-sort") && fullA100.includes("colab-gpu-hd is-disabled"), "达上限后未选行禁用拖动");
    await act("gpu-down", 1);
    await act("gpu-rm", 0);
    has(row("A100"), 'aria-label="A100 高内存" data-cgrab="gpu-mem" data-tid="0" checked');
    has(row("A100"), "第 1 顺位");
    has(row("A100"), "~167 GB");
    // 取消后重新勾选 T4 应追加到末尾，再移除以保持后续断言基线
    await act("gpu-add", "T4");
    has(row("T4"), "第 3 顺位");
    await act("gpu-rm", 2);
    await act("gpu-add", "v6e1");
    await act("gpu-add", "v5e1");
    await act("gpu-up", 3);
    await act("gpu-add", "G4");
    await act("gpu-add", "H100");
    for (const name of ["L4", "G4", "H100", "v5e1", "v6e1"]) {
      has(row(name), "固定高内存");
      ok(!row(name).includes('data-cgrab="gpu-mem"'), name + " 选中后仍不可切换");
    }
    run(B, 'CGRAB.cfg.targets.slice(1).forEach(t => t.high_mem = true)');
    await act("save-cfg");
    ok(run(B, '!!CGRAB.err'), "保存失败保留草稿");
    failGrab = false;
    await act("save-cfg");
    const saved = calls.filter(([u]) => u.endsWith("/grab/settings"));
    ok(saved.length === 2 && saved.every(([, b]) => b.interval_s === 30 && b.default_wait_h === null &&
      JSON.stringify(b.targets) === JSON.stringify([{accel:"A100", high_mem:true}, {accel:"L4", high_mem:false},
        {accel:"v5e1", high_mem:false}, {accel:"v6e1", high_mem:false},
        {accel:"G4", high_mem:false}, {accel:"H100", high_mem:false}])), "混合档位与巡检设置一起重试，固定档位统一归零");
    ok(!calls.some(([u]) => u.endsWith("/config")), "混合档位不双写");
    calls.length = 0;
    await act("gpu-reset");
    has(el(B, "drwp").innerHTML, "系统默认顺位");
    // 0 选时向上拖动未选机型自动勾选并排第 1 顺位，之后恢复清空态继续保存校验
    dropGrab({dataset: {cgrabAccel: "L4"}}, 1, 0);
    ok(run(B, 'CGRAB.cfg.targets.map(t => t.accel).join(",")') === "L4", "0 选时向上拖入未选机型自动勾选置顶");
    await act("gpu-reset");
    await act("save-cfg");
    const writes = calls.filter(([u]) => u.endsWith("/config") || u.endsWith("/grab/settings"));
    ok(writes.length === 2 && writes[0][0].endsWith("/config") && writes[0][1].gpu_order.length === 0 &&
      writes[0][1].high_mem === false && writes[1][1].targets === null, "先清旧池回退再解除覆盖");
    ok(run(B, 'colabConfiguredTargets({grab:{explicit_targets:false},targets:[{accel:"T4"}]}, {gpu_order:[]}).length === 0'), "默认 T4 不固定成显式档位");

    run(B, 'nav("#/colab"); nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    calls.length = 0;
    run(B, 'CED.form.label = "新池名"');
    await run(B, 'colabEditAct("save")');
    ok(calls.some(([u]) => u.endsWith("/config")) && !calls.some(([u]) => u.endsWith("/grab/settings")),
       "只改池名保留单独设置的抢卡档位");
    ok(calls.some(([u,b]) => u.endsWith("/config") && JSON.stringify(b) === '{"label":"新池名"}'), "只提交池名");
    calls.length = 0;
    await run(B, 'colabEditAct("save")');
    ok(!calls.some(([u]) => u.endsWith("/config") || u.endsWith("/grab/settings")), "空保存不写入");

    calls.length = 0;
    failMember = failSub = true;
    run(B, 'CED.inviteDraft.push("alice", "charlie"); CED.form.expire_at = "2030-01-02"');
    await run(B, 'colabEditAct("send-invites")');
    ok(run(B, '!!CED.err && !CED.inviteDraft.includes("alice") && CED.inviteDraft.includes("charlie")'),
       "发送邀请逐项推进，已发出移出草稿、失败项留存待重试");
    ok(run(B, '!CED.activeMembers.includes("alice") && !CED.activeMembers.includes("charlie")'),
       "发送邀请后对方为待确认状态，绝不进入正式成员或权重表");
    failMember = false;
    await run(B, 'colabEditAct("send-invites")');
    ok(run(B, 'CED.inviteDraft.length === 0'), "重试后剩余邀请全部发出");
    await run(B, 'colabEditAct("save")');
    ok(run(B, '!!CED.err'), "余额到期日失败应提示");
    failSub = false;
    await run(B, 'colabEditAct("save")');
    await run(B, 'colabEditAct("save")');
    ok(calls.filter(([u]) => u.endsWith("/members/add")).length === 3, "邀请失败后只补交失败项一次");
    ok(calls.filter(([u]) => u === "api/ephemeral/colab").length === 2, "到期日失败重试不重复写入");
    ok(!calls.some(([u]) => u.endsWith("/grab/settings")), "后续操作不重复同步档位");

    // P2 #4：实时额度 total=100, used=20, free=80，旧目录扫描合计 100 GiB -> 必须显示已用 20% 且不触发满盘告警
    const GIB_B = 1073741824;
    const drivePool = {
      pool_id: "colab:boss", owner: "boss", label: "Boss 池", members: ["boss", "amy"], shared: true, is_owner: true,
      drive: {total_gb: 100.0, used_gb: 20.0, free_gb: 80.0, trash_gb: 0.0, updated_at: snap.generated - 30},
      drive_summary: {
        at: snap.generated - 1800, shared: 0, trash: 0,
        by_user: {
          boss: {bytes: 60 * GIB_B, in_pool: true, projects: {"proj-a": 60 * GIB_B}},
          amy: {bytes: 40 * GIB_B, in_pool: true, projects: {"proj-b": 40 * GIB_B}},
        },
      },
    };
    const hDrv = run(B, `driveOwnerCard(${JSON.stringify(drivePool)})`);
    clean(hDrv, "#1173 P2#4 Drive 实时额度");
    has(hDrv, "已用 20%", "实时额度已用 20/100 GiB 必须显示已用 20%");
    ok(!hDrv.includes("已用 100%"), "绝不可被旧目录扫描之和抬高为已用 100%");
    ok(!hDrv.includes("b-bad") && !hDrv.includes("建议清理旧产物"), "实际仅用 20% 不应触发满盘告警");
    const hStrip = run(B, `colabDriveResRow(${JSON.stringify(drivePool)})`);
    has(hStrip, ">20%<", "Colab 资源框 Drive 行应显示 20% 占比徽标");
    has(hStrip, "已用 20%", "Colab 资源框 Drive 行悬停应保留已用 20%");
    has(hStrip, 'href="#/colab/drive/colab%3Aboss"', "Colab 资源框 Drive 行 href 指向对应池独立抽屉");
    has(hStrip, 'data-drw="#/colab/drive/colab%3Aboss"', "Colab 资源框 Drive 行打开对应池独立抽屉");
  });

  ta("overview", "#1173 Codex R2 4条P2：personal_pool 归属、paused 恢复入口、普通算力池共享清单 vs 直投尾日志宿主", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const manHost = {
      id: "colab-man-alice", label: "Alice 手工 T4", ephemeral: true, kind: "colab", personal_pool: "colab:alice",
      accel: "T4", spec: "T4", cu_rate: 1.96, instance_id: "i-ma", project: "proj-a", started_at: snap.generated - 600, worker_up: true,
      caps: {source: "ephemeral", link: "push", ops: ["stop"], runner: "external", home: ["ephemeral", "colab-man-alice"], disk_scan: "none", claim: false, lifetime: "ttl", deadline: true, billing: "hourly", platform_ops: "none", tenancy: "ephemeral", keepalive: "none", pool: null},
      status: {t: snap.generated - 10, info: {gpus: [{i: 0, uuid: "G-MA", name: "Tesla T4", used: 2048, total: 15360, util: 40}], nproc: 2, cpu_quota: 2, cpu_used: 0.5, mem: {used: 2.0, limit: 12.7}}, running: [], external: [], waiting: []},
    };
    const otherHost = {...manHost, id: "colab-unbound", label: "未绑池实例", personal_pool: undefined};
    const S1 = JSON.parse(JSON.stringify(snap));
    S1.hosts = [manHost, otherHost];
    S1.colab_pools = [{
      ...snap.colab_pools[1],
      pool_id: "colab:alice", owner: "alice", label: "Alice 池", members: ["alice"], shared: false, is_owner: true,
          actions: ownerActions(), viewer_role: "owner",
      grab_attention: {tripped: false, needs_reconcile: false, paused: true, paused_only: true, count: 1, title: "自动申请已暂停", msg: "所有档位暂不可用，可随时恢复"},
    }];
    const meA = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const C1 = mkCtx(ovSrc, S1, {hash: "#/colab", filename: "overview.js", me: meA});
    C1.RR = RR;
    // P2 #1（单人态）：命中 personal_pool 的手工实例展示，未绑池实例绝不混入
    const hSolo = page(C1, "#/colab");
    clean(hSolo, "#1173 R2 P2#1 单人态");
    has(hSolo, "Alice 手工 T4", "单人池应展示 personal_pool 匹配的手工实例");
    ok(!hSolo.includes("未绑池实例"), "单人池绝不可混入未绑池的其他 Colab 实例");
    // P2 #3：paused 抢卡任务呈现温和恢复提示条、入口与编辑抽屉常驻链接；侧栏不挂红色错误角标
    has(hSolo, "自动申请已暂停");
    has(hSolo, 'class="lanbar colab-att-bar"', "paused_only 提示条应使用温和样式而非红色 .bad");
    has(hSolo, 'data-drw="#/colab/grab/colab%3Aalice"', "paused 提示条必须带进入抢卡抽屉的恢复入口");
    ok(run(C1, "colabNavAlerts()") === 0, "温和 paused_only 不应触发侧栏红点告警");
    const hHome = page(C1, "#/");
    has(hHome, "已暂停", "总览 .hpool-strip 应区分显示「已暂停」");
    run(C1, 'D.colab_pools[0].grab_attention = null; nav("#/colab/edit/colab%3Aalice")');
    ok(!el(C1, "drwp").innerHTML.includes('>抢卡策略</button>'), "#1254 编辑抽屉基础配置不再重复渲染「抢卡策略」按钮（已外提至池卡顶栏）");
    has(page(C1, "#/colab"), 'data-drw="#/colab/grab/colab%3Aalice">' + run(C1, 'icon("zap")') + '抢卡策略</button>', "池主池卡顶栏应常驻外提「抢卡策略」按钮");
    // P2 #1（扩容为 2 人共享池）：手工实例依然留在 colab:alice，绝不因加成员消失
    run(C1, 'closeDrw(); D.colab_pools[0].members = ["alice", "bob"]; D.colab_pools[0].shared = true;');
    const hShared = page(C1, "#/colab");
    has(hShared, "Alice 手工 T4", "池主添加成员升级为多人共享池后，personal_pool 手工实例仍须保留");
    ok(!hShared.includes("未绑池实例"), "多人共享池同样绝不可混入未绑池实例");

    // P2 #4：普通算力池机架卡 & jobDetail & waitingTable 对共享清单传 pool:<id>，对直投传物理主机 id
    const SP = JSON.parse(JSON.stringify(OV));
    const eh = SP.hosts[0];
    eh.id = "h1";
    eh.pool_id = "p1";
    eh.status.info.gpus = [
      {i: 0, uuid: "GPU-SH", name: "RTX 4090", used: 8192, total: 24576, util: 80},
      {i: 1, uuid: "GPU-DIR", name: "RTX 4090", used: 4096, total: 24576, util: 60},
    ];
    eh.status.shared_lists = [{pool: "p1", project: "proj-a", root: "/r", jobs: "sh.txt"}];
    eh.status.running = [
      {name: "sh_job", project: "proj-a", root: "/r", queue: "sh.txt", t0: SP.generated - 300, gpus: ["GPU-SH"]},
      {name: "dir_job", project: "proj-a", root: "/r", queue: "dir.txt", t0: SP.generated - 200, gpus: ["GPU-DIR"]},
    ];
    SP.regs = [
      {host: "pool:p1", queues: [{project: "proj-a", root: "/r", jobs: "sh.txt", shared: "p1"}]},
      {host: "h1", queues: [{project: "proj-a", root: "/r", jobs: "dir.txt"}]},
    ];
    const CP = ovCtx(SP, RR);
    const hRack = run(CP, '(() => { const eh0 = D.hosts[0]; const cards = poolCardStates({id: "h1", online: true, gpus: 2, free_gpus: 0}, eh0, true); return poolRackCard({id: "h1", label: "H1", online: true, gpus: 2, free_gpus: 0}, eh0, cards, null, null, true, D.generated); })()');
    has(hRack, 'data-lt-host="pool:p1" data-lt-jobs="sh.txt" data-lt-job="sh_job"', "算力池机架卡共享清单运行任务日志必须传逻辑池 host=pool:p1");
    has(hRack, 'data-lt-host="h1" data-lt-jobs="dir.txt" data-lt-job="dir_job"', "算力池机架卡直投运行任务日志必须传物理机 host=h1");
    const jdSh = run(CP, 'jobDetail({...D.hosts[0].status.running[0], h: D.hosts[0]})');
    const jdDir = run(CP, 'jobDetail({...D.hosts[0].status.running[1], h: D.hosts[0]})');
    has(jdSh, 'data-lt-host="pool:p1"', "jobDetail 对共享清单任务必须传 host=pool:p1");
    has(jdDir, 'data-lt-host="h1"', "jobDetail 对池内直投任务必须传物理机 host=h1");
    // 复核边界：默认池 "pool" 不得拼成 "pool:pool"；POSIX 路径大小写敏感；跨项目同名清单绝不乱匹配
    const defPoolH = run(CP, 'logTailHostForJob({project: "proj-a", root: "/R", queue: "sh.txt"}, {id: "h1", status: {shared_lists: [{pool: "pool", project: "proj-a", root: "/R", jobs: "sh.txt"}]}}, [])');
    ok(defPoolH === "pool", "默认池必须解析为 pool 而非 pool:pool，实际：" + defPoolH);
    const caseDiffH = run(CP, 'logTailHostForJob({project: "proj-a", root: "/r", queue: "sh.txt"}, {id: "h1", status: {shared_lists: [{pool: "p1", project: "proj-a", root: "/R", jobs: "sh.txt"}]}}, [])');
    ok(caseDiffH === "h1", "POSIX 路径大小写不同不应误匹配共享清单，实际：" + caseDiffH);
    const foreignRegH = run(CP, 'logTailHostForJob({project: "", root: "/r", queue: "sh.txt"}, {id: "h1"}, [{host: "pool:other", queues: [{project: "proj-b", root: "/r", jobs: "sh.txt", shared: "other"}]}])');
    ok(foreignRegH === "h1", "缺少 project 时绝不可宽松匹配其他项目的同名清单，实际：" + foreignRegH);
    // 复核边界：切主冻结 paused + submit_sent 抢卡抽屉展示 last_note 与解冻按钮，且不再暴露多余的「发起只读核对」按钮
    const unfCalls = [];
    const frzFetch = async (u, o) => {
      unfCalls.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "overview.json" || u.startsWith("overview.json?")) {
        return {ok: true, status: 200, json: async () => structuredClone(SF)};
      }
      return {ok: true, status: 200, json: async () => ({ok: true, grab: {lease_frozen: false, tasks: []}})};
    };
    const SF = JSON.parse(JSON.stringify(snap));
    SF._colab_host["colab:boss"] = {
      ok: true, pool_id: "colab:boss", is_owner: true, provider: {online: true, configured: true, pending_ops: {inflight: 1, outbox: 2, manual_stops: 1}}, targets: [],
          actions: ownerActions(), viewer_role: "owner",
      grab: {lease_frozen: true, tasks: [{id: "cg-frz", status: "paused", job_name: "j_frz", last_note: "主备切换已冻结整池", attempt: {submit_sent: true, refused: false}}]},
    };
    const CF = mkCtx(ovSrc, SF, {hash: "#/colab", filename: "overview.js", fetch: frzFetch, me: {name: "boss", role: "admin", admin: true, write: true, own: ["proj-a"]}});
    CF.RR = RR;
    run(CF, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hFrz = el(CF, "drwp").innerHTML;
    has(hFrz, "主备切换已冻结整池", "抢卡抽屉应展示 t.last_note");
    has(hFrz, 'data-cgrab="unfreeze"', "切主冻结态应提供解冻整池按钮");
    has(hFrz, "解冻整池", "冻结横幅应标明解冻整池作用范围");
    ok(!hFrz.includes('data-cgrab="reconcile"') && !hFrz.includes("发起只读核对"), "不再暴露多余的发起只读核对按钮：" + hFrz);
    // B-13：首击只弹出整池解冻二次确认框，不直接发请求；取消/关闭不发送；二次确认后才 POST {unfreeze: true}
    await run(CF, 'colabGrabAct("unfreeze", "")');
    ok(!unfCalls.some(([u]) => u.endsWith("/grab/settings")), "解冻整池首击只弹出确认框不直接发请求");
    const hUnfPop = el(CF, "drwp").innerHTML;
    has(hUnfPop, "在途操作 1、待发指令 2、待停手工卡 1", "解冻确认框应展示最新未决操作计数");
    run(CF, 'popClose(); render(false);');
    await run(CF, 'colabGrabAct("unfreeze", "", "1")');
    ok(!unfCalls.some(([u]) => u.endsWith("/grab/settings")), "取消确认后不得发送解冻请求");
    await run(CF, 'colabGrabAct("unfreeze", "")');
    await run(CF, 'colabGrabAct("unfreeze", "", "1")');
    ok(unfCalls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/settings" && b?.unfreeze === true), "确认解冻整池应 POST /grab/settings {unfreeze: true}");
    // B-13：单任务恢复返回 lease_frozen=true 时，提示明确说明整池仍冻结，且普通成员无解冻按钮
    const resFrozenFetch = async (u) => {
      if (u === "overview.json" || u.startsWith("overview.json?")) return {ok: true, status: 200, json: async () => structuredClone(SF)};
      return {ok: true, status: 200, json: async () => ({ok: true, lease_frozen: true, task: {id: "cg-frz", status: "waiting"}})};
    };
    SF._colab_host["colab:boss"].grab.tasks = [{id: "cg-frz", status: "paused", actions: {resume: {allowed: true}}}];
    const CF2 = mkCtx(ovSrc, SF, {hash: "#/colab", filename: "overview.js", fetch: resFrozenFetch, me: {name: "boss", role: "admin", admin: true, write: true, own: ["proj-a"]}});
    CF2.RR = RR;
    run(CF2, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    await run(CF2, 'colabGrabAct("resume", "cg-frz")');
    has(el(CF2, "drwp").innerHTML, "任务已恢复，整池仍冻结", "单任务恢复后若整池仍冻结应明确提示");
    const SM = JSON.parse(JSON.stringify(snap));
    SM._colab_host["colab:boss"] = {ok: true, pool_id: "colab:boss", is_owner: false, provider: {online: true, configured: true}, targets: [], grab: {lease_frozen: true, tasks: []}};
    const CM = mkCtx(ovSrc, SM, {hash: "#/colab", filename: "overview.js", me: meA});
    CM.RR = RR;
    run(CM, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    ok(!el(CM, "drwp").innerHTML.includes('data-cgrab="unfreeze"'), "非池主成员不可见解冻整池按钮");
    // R3 P2 #2：余额 0 + 月度订阅 + 历史手填 expire_at 且 pre_open=false 时，colabExpireFor 与 colabNavAlerts 绝不误报过期红点
    ok(run(CF, 'colabExpireFor({balance: 0, pre_open: false, lots: [], next_lot: null, expire_at: "2020-01-01", effective_expire_at: "2020-01-01"}, D.generated) === null'),
      "pre_open=false 且 lots 为空时 colabExpireFor 必须返回 null");
    const S0Exp = JSON.parse(JSON.stringify(snap));
    S0Exp.colab_pools = [{
      ...snap.colab_pools[1], pool_id: "colab:alice", owner: "alice", is_owner: true, balance: 0, rate: 0, active: 0,
      pre_open: false, lots: [], next_lot: null, expire_at: "2020-01-01", effective_expire_at: null, grab_attention: null,
    }];
    const C0Exp = mkCtx(ovSrc, S0Exp, {hash: "#/colab", filename: "overview.js", me: meA});
    C0Exp.RR = RR;
    ok(run(C0Exp, "colabNavAlerts()") === 1, "余额 0 仅计 1 条低余额提醒，绝不可叠加已过期红点（应为 1 而非 2）");
    ok(run(C0Exp, "D.colab_pools[0].balance = null; colabNavAlerts()") === 0, "无低余额且 pre_open=false 隐藏历史过期日时红点数应为 0");
  });

  ta("overview", "#1184 #/colab 双角色透明 AI 引导：池主离线展示引导卡与3步手动折叠、在线自动隐藏但编辑抽屉常驻、成员仅见零配置使用入口且守脱敏边界", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const fakeFetch = async u => {
      if (u === "api/hosts/external/candidates") return {ok: true, status: 200, json: async () => ({candidates: []})};
      if (u.endsWith("/host")) {
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", is_owner: true, provider: {online: true, configured: true}, targets: [], grab: {tasks: []}})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(snap)};
    };
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};

    // 1. 池主未连入本机供给端（provider_online=false）：主卡片展示池主实时上手进度清单 + AI 提示词 + 折叠手动命令，不含明文令牌
    const offSnap = JSON.parse(JSON.stringify(snap));
    offSnap.colab_pools = [{...snap.colab_pools[0], provider_online: false, provider_info: {online: false, reconciled: false, configured: false}}];
    const COff = mkCtx(ovSrc, offSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    COff.RR = RR;
    const hOff = page(COff, "#/colab");
    clean(hOff, "#1184 池主未连入 #/colab");
    has(hOff, 'data-colab-onboard="colab:boss"', "池主未连入供给端时应展示上手清单");
    has(hOff, "池主上手进度");
    has(hOff, "复制给 AI 自动接入");
    has(hOff, "不用 AI，手动命令");
    has(hOff, "labmon update");
    has(hOff, "labmon colab drive-setup --pool colab:boss --json");
    has(hOff, "labmon colab host token --pool colab:boss --save");
    has(hOff, "labmon colab host install --pool colab:boss");
    has(hOff, "labmon colab host status --pool colab:boss");
    has(hOff, 'data-colab-cli-note="1"', "未连接 CLI 时池主上手清单应展示轻提示");
    const offOwnerPrompt = run(COff, 'colabOwnerOnboardPrompt("colab:boss", D.colab_pools[0])');
    ok(offOwnerPrompt.split("\n").length <= 5, "池主提示词应精简为 ≤ 5 行");
    has(offOwnerPrompt, "colab.md", "池主提示词应回指 colab.md");
    ok(!offOwnerPrompt.includes("labmon colab drive push-out") && !offOwnerPrompt.includes("LABMON_OUT_DIR") && !offOwnerPrompt.includes("切单/释卡前要求确认 Google Drive 同步完成"),
      "应急 push-out、目录布局与开关配置细节应收回 colab.md");
    const COffTok = mkCtx(ovSrc, structuredClone(offSnap), {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...bossMe, tokens: [{id: "t1", name: "cli", scopes: ["admin"], until: null}]}});
    COffTok.RR = RR;
    ok(!page(COffTok, "#/colab").includes('data-colab-cli-note="1"'), "池主已有未过期 CLI 令牌时不应显示未连 CLI 提示");
    ok(!hOff.includes("lmcp_") && !hOff.includes("Bearer "), "池主 AI 引导卡绝不可含明文令牌");
    ok(hOff.indexOf('data-colab-onboard="colab:boss"') < hOff.indexOf('class="pool-ws-grid"'), "引导卡应位于主工作区网格上方，不破坏 54:46 双栏与 4 Tab 高度");

    // 2. 池主本机供给端在线（provider_online=true）：主卡片上手清单自动收起不占版面，编辑抽屉「本机供给端与 Drive 体检」默认 AI 优先 + 手动命令折叠
    const onSnap = JSON.parse(JSON.stringify(snap));
    onSnap.colab_pools = [{...snap.colab_pools[0], provider_online: true}];
    const COn = mkCtx(ovSrc, onSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    COn.RR = RR;
    const hOn = page(COn, "#/colab");
    clean(hOn, "#1184 池主在线 #/colab");
    ok(!hOn.includes('data-colab-onboard="colab:boss"'), "池主全部就绪后应自动收起主卡片上手清单");
    ok(!hOn.includes("池主上手进度"), "在线就绪后主卡片不应残留上手清单标题");
    run(COn, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hDrwOn = el(COn, "drwp").innerHTML;
    clean(hDrwOn, "#1184 池主在线编辑抽屉");
    has(hDrwOn, "复制给 AI 自动处理", "供给端体检区默认主按钮应为「复制给 AI 自动处理」");
    has(hDrwOn, "不用 AI，手动命令与令牌管理", "手动命令与令牌管理应锁进折叠框");
    has(hDrwOn, "labmon colab host token --pool colab:boss --save");
    has(hDrwOn, "labmon colab host install --pool colab:boss", "折叠区内应保留常驻安装命令 install");
    has(hDrwOn, "labmon colab host run --pool colab:boss", "折叠区内应保留前台调试命令 run");
    ok(!hDrwOn.includes("lmcp_"), "编辑抽屉 AI 提示词绝不可含明文令牌");

    // 3. 共享池非池主成员（is_owner=false）：不显示供给端安装引导，但池头有「复制给 AI 使用此池」且详情抽屉提供成员零配置提示词
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = [{
      ...snap.colab_pools[0],
      is_owner: false, viewer_role: "member", actions: {},
      provider_online: false,
    }];
    delete memSnap.colab_pools[0].subscription;
    delete memSnap.colab_pools[0].lots;
    delete memSnap.colab_pools[0].drive;
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const CMem = mkCtx(ovSrc, memSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CMem.RR = RR;
    const hMem = page(CMem, "#/colab");
    clean(hMem, "#1184 共享池成员 #/colab");
    ok(!hMem.includes('data-colab-onboard='), "共享池非池主成员即使供给端未在线也不应看到池主接入引导卡");
    ok(!hMem.includes("colab host token") && !hMem.includes("colab host install"), "非池主成员页面绝不可出现供给端令牌或安装步骤");
    ok(!hMem.includes("data-compute-ai="), "非池主成员共享池顶栏不应再渲染泛用「复制给 AI」按钮");
    has(hMem, 'class="copy-id sm" data-copy="colab:boss"', "共享池卡片顶栏应提供可点击复制的池 ID");
    const memPrompt = run(CMem, 'colabMemberOnboardPrompt(D.colab_pools[0])');
    ok(!memPrompt.includes("无需 Google 账号"), "成员提示词不应再含过时「无需 Google 账号」说法");
    has(memPrompt, "labmon colab pools --json", "成员提示词应引导 AI 自动发现共享目录");
    has(memPrompt, "启动本机供给端", "成员提示词应明确无需启动本机供给端");
    has(memPrompt, "users/amy/projects/<proj>/", "启用 Drive 同步的共享池成员提示词应附带双层目录说明");
    has(memPrompt, "/shared/");
    ok(!memPrompt.includes("colab host token") && !memPrompt.includes("colab host install"), "成员提示词绝不可含供给端安装命令");
    // #1520 未连 CLI 时成员提示词默认走 cliReady=false 兜底；未收起的成员上手清单展示轻量提示，存在未过期令牌时隐藏
    has(memPrompt, "从上述地址安装 CLI 与 skill", "无有效 CLI 令牌时提示词应带安装兜底");
    const memNewSnap = structuredClone(memSnap);
    memNewSnap.colab_pools[0].member_stats = [{user: "amy", role: "member", cu_total: 0, running: 0, queued: 0}];
    memNewSnap.colab_pools[0].waiting = [];
    memNewSnap.colab_pools[0].warm_cards = [];
    memNewSnap.colab_pools[0].job_counts = {queued: 0, running: 0, done: 0, failed: 0};
    memNewSnap.colab_pools[0].cu_summary = {total_cu: 0, by_user: {}, rows: []};
    memNewSnap.colab_pools[0].my_drive = {state: "shared", folder_id: "f1"};
    const CMemNew = mkCtx(ovSrc, memNewSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CMemNew.RR = RR;
    const hMemNew = page(CMemNew, "#/colab");
    has(hMemNew, 'data-colab-checklist="member"', "新入池成员应展示成员上手清单");
    has(hMemNew, "进度 2 / 4", "成员上手清单应含全站一次的 Drive 授权独立步骤（共 4 步）");
    has(hMemNew, "labmon colab drive-login", "成员上手清单应说明首次需运行一次 drive-login");
    has(hMemNew, "0600", "成员上手清单应明确凭据 0600 留本机");
    ok(!hMemNew.includes('data-colab-member-drive-login="colab:boss"'), "已升级为独立 Drive 授权步骤，不再重复展示折叠提前授权框");
    has(hMemNew, 'data-colab-drive-auth-guide="1"', "成员独立 Drive 授权步骤应内嵌 2 步 SVG 示意图");
    has(hMemNew, 'data-copy="labmon colab drive-login"');
    has(hMemNew, "完成本机 Google Drive 首次授权（全站仅需一次）");
    ok(!hMem.includes('data-colab-drive-auth-guide="1"'), "已跑过首单收起清单时不应展示 Drive 授权引导");
    // 英文双语回归成员授权步骤与 SVG 引导
    const CMemNewEn = mkCtx(ovSrc, structuredClone(memNewSnap), {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, lang: "en", resolved_lang: "en"}});
    CMemNewEn.RR = RR;
    const hMemNewEn = page(CMemNewEn, "#/colab");
    has(hMemNewEn, "Authorize Google Drive locally (once across all pools)");
    has(hMemNewEn, "labmon colab drive-login");
    has(hMemNewEn, "Advanced");
    has(hMemNewEn, "Continue");
    ok(!/[\u4e00-\u9fff]/.test(hMemNewEn.split('data-colab-drive-auth-guide="1"')[1].split("</svg>")[0]), "英文 Drive 授权引导与 SVG 示意图不应混入中文");
    has(hMemNew, 'data-colab-cli-note="1"', "未连接 CLI 时成员上手清单应展示轻提示");
    has(hMemNew, 'href="#/me/tokens"', "CLI 轻提示应指向令牌页");
    const CMemTok = mkCtx(ovSrc, structuredClone(memNewSnap), {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, tokens: [{id: "t1", name: "cli", scopes: ["project"], until: null}]}});
    CMemTok.RR = RR;
    const hMemTok = page(CMemTok, "#/colab");
    ok(!hMemTok.includes('data-colab-cli-note="1"'), "已有未过期 CLI 令牌时不应显示未连 CLI 提示");
    const memPromptReady = run(CMemTok, 'colabMemberOnboardPrompt(D.colab_pools[0])');
    ok(!memPromptReady.includes("从上述地址安装 CLI 与 skill"), "已有未过期 CLI 令牌时提示词应使用轻量兜底");
    has(memPromptReady, "labmon update");
    const CMemExp = mkCtx(ovSrc, structuredClone(memNewSnap), {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, tokens: [{id: "t0", name: "old", scopes: ["project"], until: Math.floor(Date.now() / 1000) - 60}]}});
    CMemExp.RR = RR;
    has(page(CMemExp, "#/colab"), 'data-colab-cli-note="1"', "仅含已过期 CLI 令牌时仍应提示未连接 CLI");
    // #1184 审查 P2 回归：显式关闭 Drive 同步但保留历史 drive_summary（含 at/shared/by_user）与 pool_root 时，成员提示词绝不误导已启用同步
    const memPromptOff = run(CMem, 'colabMemberOnboardPrompt({...D.colab_pools[0], effective_require_drive_sync: false, require_drive_sync: false, pool_root: "labmon_pool", drive_summary: {at: D.generated - 60, shared: 1024, by_user: {amy: {bytes: 2048, in_pool: true}}, trash: 0}})');
    ok(!memPromptOff.includes("已启用 Google Drive 同步") && !memPromptOff.includes("共享 Drive 目录约定"),
      "effective_require_drive_sync=false 且保留历史 drive_summary.at 时绝不可误导成员已启用 Google Drive 同步");
    const memPromptScanOnly = run(CMem, 'colabMemberOnboardPrompt({pool_id: "colab:boss", label: "无同步池", drive_summary: {at: D.generated - 30, shared: 512, by_user: {}}})');
    ok(!memPromptScanOnly.includes("已启用 Google Drive 同步"), "仅存在 drive_summary.at 空间扫描摘要且未开启同步时不得误判为已启用同步");
    const memPromptLegacy = run(CMem, 'colabMemberOnboardPrompt({pool_id: "colab:boss", label: "旧快照池", require_drive_sync: true})');
    has(memPromptLegacy, "users/amy/projects/<proj>/", "旧快照缺失 effective_require_drive_sync 时应向后兼容 require_drive_sync=true");
    run(CMem, 'nav("#/colab/edit/colab%3Aboss")');
    const hMemDrw = el(CMem, "drwp").innerHTML;
    clean(hMemDrw, "#1184 共享池成员池详情抽屉");
    has(hMemDrw, "让 AI 使用此共享池");
    has(hMemDrw, "复制给 AI 使用此池");
    ok(!hMemDrw.includes("AI 自动发现") && !hMemDrw.includes("SSH 私钥"), "成员抽屉不应堆多余药丸或无关 SSH 私钥免责声明");
    ok(!hMemDrw.includes("colab host token") && !hMemDrw.includes("colab host install") && !hMemDrw.includes("生成供给端令牌"),
      "非池主成员池详情抽屉严守脱敏边界，绝不展示池主令牌或供给端安装步骤");

    // 4. 空池态（无任何 Colab 池与旧 my_colab）：对称双路径选项卡，点开后展开分步骤清单 + 恶意字符转义安全
    const emptySnap = JSON.parse(JSON.stringify(snap));
    emptySnap.colab_pools = [];
    delete emptySnap.my_colab;
    emptySnap.hosts = [];
    const CEmpty = mkCtx(ovSrc, emptySnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CEmpty.RR = RR;
    const hEmpty = page(CEmpty, "#/colab");
    clean(hEmpty, "#1184 空池态 #/colab");
    has(hEmpty, 'data-colab-onboard="colab:amy"');
    has(hEmpty, 'data-colab-cli-note="1"', "未连接 CLI 时零池引导卡应展示轻提示");
    const CEmptyTok = mkCtx(ovSrc, structuredClone(emptySnap), {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, tokens: [{id: "t1", name: "cli", scopes: ["project"], until: null}]}});
    CEmptyTok.RR = RR;
    ok(!page(CEmptyTok, "#/colab").includes('data-colab-cli-note="1"'), "已有未过期 CLI 令牌时零池引导卡不应显示未连 CLI 提示");
    has(hEmpty, 'data-colab-role="member"');
    has(hEmpty, 'data-colab-role="owner"');
    has(hEmpty, "用别人共享的 Colab");
    has(hEmpty, "接入自己的 Colab");
    ok(!hEmpty.includes('data-colab-guide-panel='), "空池态默认展示两张对称选项卡，未点开时不展开步骤面板");
    run(CEmpty, 'colabPoolAct("guide-role", {role: "owner"})');
    const hEmptyOwn = el(CEmpty, "view").innerHTML;
    clean(hEmptyOwn, "#1184 空池态展开池主步骤");
    has(hEmptyOwn, 'data-colab-guide-panel="owner"');
    has(hEmptyOwn, "复制给 AI 自动接入");
    has(hEmptyOwn, "labmon colab host token --pool colab:amy --save");

    const evilSnap = JSON.parse(JSON.stringify(offSnap));
    evilSnap.colab_pools[0].label = "池" + BAD;
    evilSnap.colab_pools[0].pool_root = "r" + BAD;
    const CEvil = mkCtx(ovSrc, evilSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    CEvil.RR = RR;
    clean(page(CEvil, "#/colab"), "#1184 恶意字段转义");
  });
  ta("overview", "Colab 概览进度变化才补读打开的抢卡抽屉，保留调频草稿", async () => {
    const snap = structuredClone(J("overview_colab.json"));
    const host = snap._colab_host["colab:boss"];
    delete snap._colab_host;
    const reads = [];
    const C = mkCtx(ovSrc, snap, {hash:"#/colab", filename:"overview.js", me:ADMIN_ME});
    C.fetch = async u => {
      reads.push(u);
      return {ok:true, status:200, json:async () => structuredClone(u === "overview.json" ? snap : host)};
    };
    run(C, 'CGRAB = {pid:"colab:boss", data:{is_owner:true}, cfg:{interval_s:"123"}}');
    C.document.activeElement = {closest: () => ({type:"text"})};
    await run(C, "poll(undefined, true)");
    snap.colab_pools.find(p => p.pool_id === "colab:boss").grab_progress.next_check_at = snap.generated + 123;
    await run(C, "poll(undefined, true)");
    await new Promise(resolve => setTimeout(resolve, 0));
    ok(reads.join() === "overview.json,overview.json,api/colab/pools/colab:boss/host", "只在进度变化时读取一次本地详情：" + reads);
    ok(run(C, 'CGRAB.data.grab && CGRAB.cfg.interval_s === "123" && PENDING'), "已刷新任务数据并保留编辑草稿");
    let release, hosts = 0;
    const fetchSnap = C.fetch;
    C.fetch = async u => {
      if (u === "overview.json") return fetchSnap(u);
      const version = ++hosts;
      const body = new Promise(resolve => { release = () => resolve({...host, version}); });
      return {ok:true, status:200, json: () => body};
    };
    const progress = snap.colab_pools.find(p => p.pool_id === "colab:boss").grab_progress;
    for (let i = 0; i < 3; i++) {
      progress.next_check_at++;
      await run(C, "poll(undefined, true)");
    }
    ok(hosts === 1, "读取中多次进度变化不得并发请求");
    release();
    await new Promise(resolve => setTimeout(resolve, 0));
    ok(hosts === 2, "在途进度变化应合并补读一次");
    release();
    await new Promise(resolve => setTimeout(resolve, 0));
    ok(hosts === 2 && run(C, 'CGRAB.data.version === 2 && CGRAB.cfg.interval_s === "123"'), "补读应用最新详情且不覆盖草稿");
    const last = run(C, 'colabGrabLoad(CGRAB.pid, true)');
    await run(C, 'colabGrabLoad(CGRAB.pid, true)');
    run(C, "colabGrabLeave()");
    release();
    await last;
    ok(hosts === 3 && run(C, "CGRAB === null"), "关闭后不得补读或重开抽屉");
  });
  ta("overview", "#1190 编辑抽屉高级策略分层排版、主卡自动抢卡进度直显与热卡/供给端高频动作", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:boss"])};
      }
      if (u === "api/hosts/external/candidates") {
        return {ok: true, status: 200, json: async () => ({candidates: [{name: "amy"}, {name: "bob"}]})};
      }
      if (/^api\/colab\/pools\/colab:[^/]+\/(cards\/release|sync|grab\/(settings|pause|resume|cancel|reconcile|try_now))$/.test(u)) {
        return {
          ok: true, status: 200,
          json: async () => ({
            ok: true,
            session_name: body?.session_name || "labmon-pool-boss-02",
            dispatched: u.endsWith("/try_now") ? [{op_id: "new-demo"}] : [],
            msg: u.endsWith("/sync") ? "已通知本机供给端立即同步余额与会话" : undefined,
          }),
        };
      }
      if (u === "api/me") {
        return {ok: true, status: 200, json: async () => structuredClone(bossMe)};
      }
      if (u === "overview.json" || u.startsWith("overview.json?")) {
        return {ok: true, status: 200, json: async () => structuredClone(snap)};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. 主卡直显自动抢卡进度区（池主带完整控制按钮；无活跃抢卡池仅收进池头「更多 ▾」菜单，杜绝名实不符的「自动申请记录」）
    const hOwner = page(C, "#/colab");
    clean(hOwner, "#1190 池主 #/colab 主卡");
    has(hOwner, 'data-colab-grab-panel="colab:boss"', "有活跃抢卡的池应直显自动抢卡进度面板");
    ok(!hOwner.includes('data-colab-grab-panel="colab:amy"'), "无活跃抢卡与冻结的单人池不应展开抢卡进度面板");
    ok(!hOwner.includes("自动申请记录"), "全页应去除名实不符的「自动申请记录」");
    has(hOwner, "第 2 次尝试", "主卡抢卡进度区应展示尝试次数");
    has(hOwner, "档位冷却", "主卡抢卡进度区应展示冷却中的档位信息");
    has(hOwner, "data-cgrab-cd=", "主卡抢卡进度区应提供冷却倒计时节点");
    has(hOwner, 'data-cp-act="grab-try"', "池主对等待中抢卡任务应有「立即试抢」按钮");
    has(hOwner, 'data-cp-act="grab-pause"', "池主应有「暂停」按钮");
    has(hOwner, 'data-cp-act="grab-resume"', "池主对异常暂停任务应有「恢复」按钮");
    has(hOwner, 'data-popmenu="colab-grab-more"', "主卡抢卡红字危险操作「取消本次申请」应经 popMenu「更多 ▾」收纳");
    ok(!hOwner.includes('data-cp-act="grab-cancel"'), "初始未展开菜单时不应在主卡抢卡任务行尾直接平铺红字「取消本次申请」按钮");
    has(hOwner, "自动抢卡", "池主抢卡面板应提供名实一致的「自动抢卡」抽屉入口");
    ok(!hOwner.includes("桶"), "主卡文案严禁出现「桶」等内部术语");

    // 2. 运行中热卡单价与预算/超时保护余量 + 空闲热卡 warm_idle 经 popMenu「更多 ▾」-> subPops -> popConfirm 二次确认 + 池头「更多 ▾」收纳「立即同步余额与会话」
    has(hOwner, "约 <b>11.8</b> CU/h", "运行中热卡应直接展示估算单价 CU/h");
    has(hOwner, "单任务止损 <b>17.6/30.0</b> CU", "运行中热卡应直接展示单任务止损余量");
    has(hOwner, "按拼卡并发数平摊估算，达到 80% 先预警，达到 100% 时先尝试保存断点再停单", "单任务止损悬停提示应说明平摊与 80%/100% 机制");
    has(hOwner, "时长 <b>90/360</b> 分", "运行中热卡应直接展示单任务超时保护余量");
    has(hOwner, 'data-popmenu="colab-warm-more"', "warm_idle 空闲热卡应通过 popMenu「更多 ▾」收纳红字危险操作");
    ok(!hOwner.includes("立即释卡（省 CU）"), "初始未展开菜单时不应在空闲热卡行尾直接平铺红字「立即释卡（省 CU）」按钮");
    run(C, 'popToggle("menu:colab-pool-more", "colab:boss", {route: location.hash}); render(false);');
    const hPoolMore = el(C, "view").innerHTML;
    has(hPoolMore, 'data-cp-act="sync-provider"', "池主「更多 ▾」菜单应提供「立即同步余额与会话」一键刷新入口");
    const morePopM = hPoolMore.match(/<div class="popmenu"[^>]*>[\s\S]*?<\/div>\s*<\/div>/)?.[0] || "";
    ok(!morePopM.includes("自动抢卡"), "#1254 池主「更多 ▾」菜单不得重复收纳已外提的「自动抢卡」项");
    run(C, 'popClose(); render(false);');
    // 展开 popMenu「更多 ▾」：显示带 danger 的「立即释卡（省 CU）」菜单项
    run(C, 'popToggle("menu:colab-warm-more", "colab:boss:labmon-pool-boss-02", {route: location.hash}); render(false);');
    const hWarmMenu = el(C, "view").innerHTML;
    clean(hWarmMenu, "#1190 R2 空闲热卡更多菜单");
    has(hWarmMenu, 'class="pm-item danger"', "更多菜单中「立即释卡（省 CU）」应标为危险菜单项");
    has(hWarmMenu, 'data-cp-act="release-warm"', "更多菜单项应绑定 release-warm 动作");
    has(hWarmMenu, "立即释卡（省 CU）", "展开更多菜单后应展示「立即释卡（省 CU）」");
    // 点击菜单项首击：经 subPops 原地切换为 popConfirm 二次确认，不直接发请求
    await run(C, 'colabPoolAct("release-warm", {cpid: "colab:boss", sname: "labmon-pool-boss-02", hid: "colab-l4-idle"})');
    ok(!calls.some(([u]) => u.endsWith("/cards/release")), "立即释卡首击只经 subPops 弹出确认框不直接发请求");
    const hWarmConfirm = el(C, "view").innerHTML;
    clean(hWarmConfirm, "#1190 R2 空闲热卡 subPops 二次确认");
    has(hWarmConfirm, 'role="dialog"', "首击菜单项后应原地切至 subPops 确认对话框");
    has(hWarmConfirm, 'data-cp-yes="1"', "subPops 确认框应含确认提交按钮");
    has(hWarmConfirm, "确认立即释卡（省 CU）", "确认框按钮文案应明确");
    // 校验主机 ID 不匹配时拦截误操作
    await run(C, 'colabPoolAct("release-warm", {cpid: "colab:boss", sname: "labmon-pool-boss-02", hid: "wrong-host-id", cpYes: "1"})');
    ok(!calls.some(([u]) => u.endsWith("/cards/release")), "主机 ID 不匹配时不得触发释卡");
    // 确认后命中 /cards/release 接口
    await run(C, 'colabPoolAct("release-warm", {cpid: "colab:boss", sname: "labmon-pool-boss-02", hid: "colab-l4-idle", cpYes: "1"})');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/cards/release" && b?.session_name === "labmon-pool-boss-02"), "确认后应命中 /cards/release 接口");
    // 一键同步余额与会话
    await run(C, 'colabPoolAct("sync-provider", {cpid: "colab:boss"})');
    ok(calls.some(([u]) => u === "api/colab/pools/colab:boss/sync"), "一键同步应请求 /sync 接口");
    has(el(C, "view").innerHTML, "已通知本机供给端立即同步余额与会话", "同步后应给出即时反馈");
    // 主卡抢卡动作：立即试抢直接发 try_now；暂停走二次确认；取消经 popMenu -> subPops -> popConfirm 二次确认
    await run(C, 'colabPoolAct("grab-try", {cpid: "colab:boss", tid: "cg-wait-1"})');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/try_now" && b?.id === "cg-wait-1"), "立即试抢应请求 /grab/try_now");
    await run(C, 'colabPoolAct("grab-pause", {cpid: "colab:boss", tid: "cg-wait-1"})');
    ok(!calls.some(([u]) => u === "api/colab/pools/colab:boss/grab/pause"), "主卡暂停首击应先确认");
    await run(C, 'colabPoolAct("grab-pause", {cpid: "colab:boss", tid: "cg-wait-1", cpYes: "1"})');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/pause" && b?.id === "cg-wait-1"), "确认后应请求 /grab/pause");
    await run(C, 'colabPoolAct("grab-resume", {cpid: "colab:boss", tid: "cg-trip-1"})');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/resume" && b?.id === "cg-trip-1"), "主卡恢复应请求 /grab/resume");
    // 主卡「取消本次申请」：popMenu「更多 ▾」-> subPops 原地 popConfirm -> 确认提交
    run(C, 'popToggle("menu:colab-grab-more", "card:colab:boss:cg-wait-1", {route: location.hash}); render(false);');
    const hGrabMore = el(C, "view").innerHTML;
    clean(hGrabMore, "#1190 R2b 主卡抢卡更多菜单");
    has(hGrabMore, 'class="pm-item danger"', "主卡抢卡更多菜单中「取消本次申请」应标为危险菜单项");
    has(hGrabMore, 'data-cp-act="grab-cancel"', "主卡抢卡更多菜单项应绑定 grab-cancel 动作");
    has(hGrabMore, "取消本次申请", "展开更多菜单后应展示「取消本次申请」");
    await run(C, 'colabPoolAct("grab-cancel", {cpid: "colab:boss", tid: "cg-wait-1"})');
    ok(!calls.some(([u]) => u === "api/colab/pools/colab:boss/grab/cancel"), "主卡取消申请首击只经 subPops 弹确认不直接发请求");
    const hGrabCancelPop = el(C, "view").innerHTML;
    clean(hGrabCancelPop, "#1190 R2b 主卡取消申请 subPops 二次确认");
    has(hGrabCancelPop, 'role="dialog"', "主卡首击取消菜单项后应原地切至 subPops 确认对话框");
    has(hGrabCancelPop, "确认取消本次申请", "主卡取消确认框按钮文案应明确");
    await run(C, 'colabPoolAct("grab-cancel", {cpid: "colab:boss", tid: "cg-wait-1", cpYes: "1"})');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/cancel" && b?.id === "cg-wait-1"), "确认后应请求 /grab/cancel");
    // 当 cancel 是唯一动作时也必须收进「更多 ▾」菜单，绝不平铺红字按钮
    const onlyCancelHtml = run(C, 'colabGrabActionBtns("colab:boss", {id: "cg-only", actions: {cancel: {allowed:true,confirm:true}}}, {canManage: true, leaseFrozen: true, providerOnline: true, busy: false, now: D.generated}, "card")');
    ok(!onlyCancelHtml.includes('class="btn mini-btn dz"'), "即使仅含危险动作也不得平铺红字按钮");
    has(onlyCancelHtml, 'data-popmenu="colab-grab-more"', "危险动作必须收进 popMenu 更多菜单");

    // 3. 编辑抽屉：「CU 额度与保护」独立折叠区 + 「高级策略」仅留纯调度参数 + 移除 default_max_cu 输入框
    run(C, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#1190/#1522 编辑抽屉 CU 保护与高级策略分层");
    has(hEdit, 'data-cedfold="cu_guard"', "应存在独立「CU 额度与保护」折叠区");
    has(hEdit, 'data-help="colab_cu_guard"', "「CU 额度与保护」折叠标题应带问号说明");
    has(hEdit, "历史止损 30 CU", "存在历史 default_max_cu 时应在折叠摘要提示");
    has(hEdit, "历史单任务止损上限：30 CU（不再建议按池统一设置）", "存在历史 default_max_cu 时应展示只读提示");
    has(hEdit, 'data-ced="clear-legacy-max-cu"', "池主应看到历史止损上限一键清除按钮");
    ok(!hEdit.includes('data-cedf="default_max_cu"'), "GUI 必须移除 default_max_cu 输入框");
    ok(hEdit.indexOf('data-colab-cap-edit="1"') < hEdit.indexOf('data-colab-keep-edit="1"')
      && hEdit.indexOf('data-colab-keep-edit="1"') < hEdit.indexOf('data-cedfold="cu_guard"')
      && hEdit.indexOf('data-cedfold="cu_guard"') < hEdit.indexOf('data-cedfold="adv"'),
      "「热卡保留」应紧跟并发上限并位于「CU 额度与保护」与高级策略上方");
    const advIdx = hEdit.indexOf('data-cedfold="adv"');
    const advPart = hEdit.slice(advIdx, hEdit.indexOf("</details>", advIdx));
    ok(!/data-cedf="(min_balance_cu|member_cu_limit|idle_release_s|idle_custom)"/.test(advPart), "高级策略不得再包含 CU 限额或旧空闲释卡输入框");
    ok(!advPart.includes("热卡空闲释卡") && !advPart.includes("空闲 "), "高级策略摘要与内容不得重复出现空闲释卡");
    has(hEdit, 'class="colab-adv-num-grid is-two"', "CU 保护双输入框分区应采用 2 列等宽网格");
    has(hEdit, "单任务超时（分）", "超时数字框应使用短单行标签");
    has(hEdit, "热卡保留", "主区应展示「热卡保留」设置");
    ok(!hEdit.includes("默认单任务超时（1–1440 分钟）") && !hEdit.includes("热卡空闲释卡（秒）") && !hEdit.includes("热卡空闲自动释卡时长（0–3600 秒"), "应彻底清除旧长标签与旧秒数输入框标签");
    has(hEdit, 'class="colab-switch"', "高级策略开关应采用现代 pill toggle 开关");
    has(hEdit, 'class="colab-eff-targets sm"', "当前生效抢卡档位应对齐展示");
    await run(C, 'colabEditAct("clear-legacy-max-cu")');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/config" && b?.default_max_cu === null), "清除按钮应提交 default_max_cu: null");
    const hEditCleared = el(C, "drwp").innerHTML;
    ok(!hEditCleared.includes('data-colab-legacy-cu="1"') && !hEditCleared.includes("历史止损 30 CU"), "清除后历史提示条与摘要应立即消失");

    // 4. 抢卡抽屉：调频保存、近期申请记录与「取消本次申请」popMenu -> subPops -> popConfirm
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hGrabDrw = el(C, "drwp").innerHTML;
    clean(hGrabDrw, "#1190 抢卡调频与记录抽屉");
    has(hGrabDrw, "机型与巡检");
    has(hGrabDrw, 'class="colab-gpu-list"');
    has(run(C, 'colabGrabTargetEditor([{accel:"T4",high_mem:false}], "")'), "T4", "无规格表的旧快照保留顺位");
    has(hGrabDrw, "近期抢卡记录");
    has(hGrabDrw, "exp_hot_4");
    has(hGrabDrw, 'data-popmenu="colab-grab-more"', "抽屉抢卡行尾危险操作应经 popMenu「更多 ▾」收纳");
    ok(!hGrabDrw.includes('data-cgrab="cancel"'), "抽屉初始态不得直接平铺红字「取消本次申请」按钮");
    run(C, 'popToggle("menu:colab-grab-more", "drawer:colab:boss:cg-wait-1", {route: location.hash}); render(false);');
    const hDrwMore = el(C, "drwp").innerHTML;
    clean(hDrwMore, "#1190 R2b 抽屉抢卡更多菜单");
    has(hDrwMore, 'class="pm-item danger"', "抽屉更多菜单中「取消本次申请」应标为危险项");
    has(hDrwMore, 'data-cgrab="cancel"', "抽屉更多菜单项应绑定 data-cgrab=cancel");
    const cancelCountBefore = calls.filter(([u]) => u === "api/colab/pools/colab:boss/grab/cancel").length;
    await run(C, 'colabGrabAct("cancel", "cg-wait-1")');
    ok(calls.filter(([u]) => u === "api/colab/pools/colab:boss/grab/cancel").length === cancelCountBefore, "抽屉首击取消只经 subPops 弹确认");
    const hDrwCancelPop = el(C, "drwp").innerHTML;
    clean(hDrwCancelPop, "#1190 R2b 抽屉取消申请 subPops 二次确认");
    has(hDrwCancelPop, 'role="dialog"', "抽屉首击取消后应原地切至 subPops 确认框");
    has(hDrwCancelPop, "确认取消本次申请", "抽屉确认框按钮文案应明确");
    await run(C, 'colabGrabAct("cancel", "cg-wait-1", "1")');
    ok(calls.filter(([u]) => u === "api/colab/pools/colab:boss/grab/cancel").length === cancelCountBefore + 1, "抽屉确认后应请求 /grab/cancel");
    run(C, 'CGRAB.cfg.interval_s = "120"; CGRAB.cfg.default_wait_h = "24";');
    await run(C, 'colabGrabAct("save-cfg", "")');
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/grab/settings" && b?.interval_s === 120 && b?.default_wait_h === 24 && b.targets[0].high_mem && !b.targets[1].high_mem), "抽屉调频保留逐档高内存");

    // 5. 共享成员只读视角：可见抢卡进度与倒计时，无任何写按钮（无立即试抢/暂停/恢复/取消/立即释卡/同步余额）
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = [{...memSnap.colab_pools[0], is_owner: false, viewer_role: "member", actions: {}}];
    for (const x of [...memSnap.colab_pools[0].grab_progress.tasks, ...memSnap.colab_pools[0].warm_cards, ...memSnap.colab_pools[0].manual_sessions]) x.actions = {};
    delete memSnap.colab_pools[0].subscription;
    delete memSnap.colab_pools[0].lots;
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const CM = mkCtx(ovSrc, memSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CM.RR = RR;
    const hMem = page(CM, "#/colab");
    clean(hMem, "#1190 共享成员 #/colab 只读视角");
    has(hMem, 'data-colab-grab-panel="colab:boss"', "共享成员应只读可见自动抢卡进度面板");
    has(hMem, "只读进度", "共享成员抢卡面板应明确标注只读进度");
    has(hMem, "data-cgrab-cd=", "共享成员应可见冷却倒计时");
    has(hMem, "第 2 次尝试", "共享成员应可见尝试次数");
    ok(!hMem.includes('data-cp-act="grab-try"') && !hMem.includes('data-cp-act="grab-pause"') && !hMem.includes('data-cp-act="grab-resume"') && !hMem.includes('data-cp-act="grab-cancel"') && !hMem.includes('data-popmenu="colab-grab-more"'),
      "共享成员绝不可看到抢卡写操作按钮或更多菜单");
    ok(!hMem.includes('data-popmenu="colab-warm-more"') && !hMem.includes('data-cp-act="release-warm"') && !hMem.includes('data-cp-act="sync-provider"'),
      "共享成员绝不可看到池主空闲释卡菜单或同步余额按钮");
    const adminSnap = JSON.parse(JSON.stringify(memSnap));
    const pool = adminSnap.colab_pools[0];
    pool.viewer_role = "admin";
    pool.warm_cards[1].actions = {release: {allowed: true, confirm: true}};
    const CA = mkCtx(ovSrc, adminSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, role: "admin", admin: true}});
    const adminHtml = page(CA, "#/colab");
    has(adminHtml, 'data-popmenu="colab-warm-more"', "已入池管理员可释放空闲卡");
    ok(!adminHtml.includes('data-cp-act="grab-pause"'), "已入池管理员不能控制抢卡");
    const old = JSON.parse(JSON.stringify(snap));
    delete old.colab_pools[0].actions;
    const COld = mkCtx(ovSrc, old, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: {...amyMe, name: "boss"}});
    const oldHtml = page(COld, "#/colab");
    has(oldHtml, "当前快照仅供查看");
    ok(!oldHtml.includes('data-popmenu="colab-warm-more"') && !oldHtml.includes('data-cp-act="grab-pause"'), "缺少池动作时不能采信子项动作");
    const before = calls.length;
    await run(COld, 'colabPoolAct("grab-pause", {cpid:"colab:boss", tid:"cg-wait-1", cpYes:"1"})');
    ok(before === calls.length, "旧快照不发送写请求");
  });
  ta("overview", "#1190 审查回归：主卡与抽屉共享抢卡动作判定（限流冷却一致）与 default_wait_h 空值回显", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const rlUntil = snap.generated + 300;
    snap.colab_pools[0].grab_progress.rate_limit_until = rlUntil;
    for (const group of [snap.colab_pools[0].grab_progress, snap._colab_host["colab:boss"].grab]) {
      group.tasks[0].actions.try_now = blocked("处于 Colab 限流冷却中");
    }
    snap._colab_host["colab:boss"].grab.rate_limit_until = rlUntil;
    snap._colab_host["colab:boss"].grab.settings = {interval_s: 180, default_wait_h: null};
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:boss"])};
      }
      if (u === "api/colab/pools/colab:boss/grab/settings") {
        snap._colab_host["colab:boss"].grab.settings = {
          interval_s: body.interval_s,
          default_wait_h: body.default_wait_h === 0 ? null : body.default_wait_h,
        };
        return {ok: true, status: 200, json: async () => ({ok: true, settings: snap._colab_host["colab:boss"].grab.settings})};
      }
      if (u === "api/me") {
        return {ok: true, status: 200, json: async () => structuredClone(bossMe)};
      }
      if (u === "overview.json" || u.startsWith("overview.json?")) {
        return {ok: true, status: 200, json: async () => structuredClone(snap)};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. 限流冷却中的 waiting 任务：主卡与抽屉的「立即试抢」均禁用且提示原因完全一致
    const hCard = page(C, "#/colab");
    clean(hCard, "#1190 R1 限流冷却主卡");
    const cardTryMatch = hCard.match(/<button[^>]*data-cp-act="grab-try"[^>]*>/);
    ok(!!cardTryMatch && cardTryMatch[0].includes(" disabled") && cardTryMatch[0].includes("处于 Colab 限流冷却中"),
      "限流冷却中主卡「立即试抢」必须禁用并带限流原因提示");
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hDrw = el(C, "drwp").innerHTML;
    clean(hDrw, "#1190 R1 限流冷却抽屉");
    const drwTryMatch = hDrw.match(/<button[^>]*data-cgrab="try_now"[^>]*>/);
    ok(!!drwTryMatch && drwTryMatch[0].includes(" disabled") && drwTryMatch[0].includes("处于 Colab 限流冷却中"),
      "限流冷却中抽屉「立即试抢」必须与主卡一致禁用并带限流原因提示");

    // 共享动作规格函数直接断言：供给端正在确认实例时也禁用
    const actsUnrec = run(C, 'colabGrabActions({id: "t1", actions: {try_now: {allowed: false, reason: "供给端正在确认运行实例"}}}, {})');
    ok(actsUnrec[0]?.id === "try_now" && actsUnrec[0]?.disabled === true && actsUnrec[0]?.reason === "供给端正在确认运行实例",
      "供给端正在确认实例时共享动作规格应禁用立即试抢");

    // 2. default_wait_h 三态回显（null -> "0"、undefined/缺失 -> "0"、24 -> "24"）与保存保留 null（同时兼容旧快照 min_min 回退）
    const cfgNull = run(C, 'colabGrabSyncCfg({grab: {settings: {interval_s: 180, default_wait_h: null}}})');
    const cfgUndef = run(C, 'colabGrabSyncCfg({grab: {settings: {interval_s: 180}}})');
    const cfgExpUndef = run(C, 'colabGrabSyncCfg({grab: {settings: {min_min: 3, max_min: 7, default_wait_h: undefined}}})');
    const cfgNum = run(C, 'colabGrabSyncCfg({grab: {settings: {interval_s: 180, default_wait_h: 24}}})');
    ok(cfgNull.default_wait_h === "0", "显式 default_wait_h: null 必须回显为 \"0\"（不限守候）");
    ok(cfgUndef.default_wait_h === "0" && cfgExpUndef.default_wait_h === "0" && cfgExpUndef.interval_s === "180", "缺失/undefined default_wait_h 应默认回显 \"0\" 且旧 min_min 兼容回退 180s");
    ok(cfgNum.default_wait_h === "24", "正整数 default_wait_h: 24 应回显为 \"24\"");
    has(hDrw, 'data-cgrabf="default_wait_h" value="0"', "抽屉打开时 default_wait_h: null 应回显 value=\"0\"");
    // 池主只调 interval_s 保存时，default_wait_h 仍序列化为 null（不静默改回 48）
    run(C, 'CGRAB.cfg.interval_s = "240";');
    await run(C, 'colabGrabAct("save-cfg", "")');
    const savedCall = calls.find(([u]) => u === "api/colab/pools/colab:boss/grab/settings");
    ok(!!savedCall && savedCall[1]?.interval_s === 240 && savedCall[1]?.default_wait_h === null,
      "仅调巡检间隔保存时必须保留 default_wait_h: null，不得静默改回 48");
    ok(run(C, 'CGRAB.cfg.default_wait_h') === "0", "保存后重载抽屉仍应回显 default_wait_h: \"0\"");
  });
  t("overview", "#1190 R2 回归：colabGrabNextInfo 纳入已就绪 waiting 任务（null/已过期）、全退避、档位全冷却与限流冷却对齐后端", () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const C = ovCtx(snap, RR);
    const now = snap.generated;
    const calc = gp => run(C, `colabGrabNextInfo(${JSON.stringify(gp)}, ${now})`);
    const baseTargets = [{accel: "A100", high_mem: true}, {accel: "L4", high_mem: false}];

    const paused = {status: "waiting", project_paused: true, next_retry_at: now + 60};
    ok(calc({targets: baseTargets, tasks: [paused], tier_cool: {L4: now + 60}}) === null,
      "项目暂停时旧重试和档位冷却不应产生试抢倒计时");
    // 1. 同时存在 next_retry_at=null（已就绪）与 next_retry_at=now+600（退避中）：绝不被退避任务推迟
    const rNullMix = calc({
      targets: baseTargets,
      next_check_at: now + 120,
      tasks: [
        {id: "t-ready", status: "waiting", next_retry_at: null},
        {id: "t-backoff", status: "waiting", next_retry_at: now + 600},
      ],
    });
    ok(rNullMix?.targetAt === now + 120 && rNullMix?.label === "下次试抢",
      "含 next_retry_at=null 与退避任务时应按池巡检时刻 now+120 计算：" + JSON.stringify(rNullMix));

    // 2. 同时存在 next_retry_at=now-10（已过重试时间）与 next_retry_at=now+600：同样不被退避任务推迟
    const rPastMix = calc({
      targets: baseTargets,
      next_check_at: now + 90,
      tasks: [
        {id: "t-past", status: "waiting", next_retry_at: now - 10},
        {id: "t-backoff", status: "waiting", next_retry_at: now + 600},
      ],
    });
    ok(rPastMix?.targetAt === now + 90 && rPastMix?.label === "下次试抢",
      "含已过重试时间任务与退避任务时应按 now+90 计算：" + JSON.stringify(rPastMix));

    // 3. 已就绪任务且 next_check_at=null（或已到点）：立即显示「即将执行」
    const rDueNow = calc({
      targets: baseTargets,
      next_check_at: null,
      tasks: [
        {id: "t-past", status: "waiting", next_retry_at: now - 10},
        {id: "t-backoff", status: "waiting", next_retry_at: now + 600},
      ],
    });
    ok(rDueNow?.targetAt === now && rDueNow?.text === "下次试抢：即将执行",
      "有已就绪任务且巡检已到点时应显示即将执行：" + JSON.stringify(rDueNow));

    // 4. 全部 waiting 任务均在退避：取最早结束退避时刻与 next_check_at 的较大值
    const rAllBackoff = calc({
      targets: baseTargets,
      next_check_at: now + 120,
      tasks: [
        {id: "t-b1", status: "waiting", next_retry_at: now + 300},
        {id: "t-b2", status: "waiting", next_retry_at: now + 600},
      ],
    });
    ok(rAllBackoff?.targetAt === now + 300,
      "全部 waiting 在退避时应取最早退避时刻 now+300：" + JSON.stringify(rAllBackoff));

    // 5. 池级 rate_limit_until 生效：晚于巡检与任务就绪时显限流冷却；若所有任务退避更晚则取全池最早试抢时刻
    const rRlDom = calc({
      targets: baseTargets,
      next_check_at: now + 120,
      rate_limit_until: now + 240,
      tasks: [{id: "t-ready", status: "waiting", next_retry_at: null}],
    });
    ok(rRlDom?.targetAt === now + 240 && rRlDom?.kind === "rl" && rRlDom?.label === "限流冷却",
      "限流晚于巡检/任务时应按限流解除时刻 now+240 计算：" + JSON.stringify(rRlDom));

    const rRlEarlier = calc({
      targets: baseTargets,
      next_check_at: now + 120,
      rate_limit_until: now + 240,
      tasks: [{id: "t-b1", status: "waiting", next_retry_at: now + 600}],
    });
    ok(rRlEarlier?.targetAt === now + 600 && rRlEarlier?.kind === "rl" && rRlEarlier?.label === "下次试抢",
      "限流早于全部任务退避时全池最早试抢时刻应为 now+600：" + JSON.stringify(rRlEarlier));

    // 6. 档位冷却：某任务有未冷却档位时不被另一任务全冷却推迟；全部任务全部档位冷却时取最早解冷
    const rCoolMix = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      tier_cool: {"A100:hm": now + 360},
      tasks: [
        {id: "t-only-a100", status: "waiting", next_retry_at: null, targets: [{accel: "A100", high_mem: true}]},
        {id: "t-any", status: "waiting", next_retry_at: null, targets: baseTargets},
      ],
    });
    ok(rCoolMix?.targetAt === now + 60,
      "存在可用未冷却档位的 waiting 任务时不应被另一任务档位冷却推迟：" + JSON.stringify(rCoolMix));

    const rCoolAll = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      tier_cool: {"A100:hm": now + 360, "L4:std": now + 200},
      tasks: [{id: "t-any", status: "waiting", next_retry_at: null, targets: baseTargets}],
    });
    ok(rCoolAll?.targetAt === now + 200 && rCoolAll?.kind === "tier" && rCoolAll?.label === "档位冷却中",
      "全部候选档位均在冷却时应取最早解冷时刻 now+200 并标「档位冷却中」：" + JSON.stringify(rCoolAll));

    const assertNoBadNum = (res, tag) => {
      if (res == null) return;
      const s = JSON.stringify(res);
      ok(!s.includes("NaN") && !s.includes("Infinity"), `${tag} 不得含 NaN/Infinity：` + s);
      if (res.targetAt != null) ok(Number.isFinite(res.targetAt), `${tag} targetAt 必须为有限数：` + s);
    };

    // 7. ineligible_tiers + tier_cool：跳过不可用档位，剩余可用档位全冷却时按最早解冷计算
    const rIneligCool = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      ineligible_tiers: {"L4:std": true},
      tier_cool: {"A100:hm": now + 300},
      tasks: [{id: "t-ic", status: "waiting", next_retry_at: null, targets: baseTargets}],
    });
    assertNoBadNum(rIneligCool, "ineligible+cool");
    ok(rIneligCool?.targetAt === now + 300 && rIneligCool?.kind === "tier" && rIneligCool?.label === "档位冷却中",
      "L4:std 不可用且 A100:hm 冷却至 now+300 时必须跳过不可用档位并等待 now+300：" + JSON.stringify(rIneligCool));

    // 8. 全部候选档位 ineligible：过滤掉无效 waiting 任务，不产生 Infinity/NaN，安全回落到 null / rlAt / coolVals
    const rAllInelig = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      ineligible_tiers: {"A100:hm": true, "L4:std": true},
      tasks: [{id: "t-all-inelig", status: "waiting", next_retry_at: null, targets: baseTargets}],
    });
    assertNoBadNum(rAllInelig, "all-ineligible");
    ok(rAllInelig === null, "全部候选档位不可用且无限流/其他冷却时应安全回落 null：" + JSON.stringify(rAllInelig));

    const rAllIneligRl = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      rate_limit_until: now + 240,
      ineligible_tiers: {"A100:hm": true, "L4:std": true},
      tasks: [{id: "t-all-inelig", status: "waiting", next_retry_at: null, targets: baseTargets}],
    });
    assertNoBadNum(rAllIneligRl, "all-ineligible-rl");
    ok(rAllIneligRl?.targetAt === now + 240 && rAllIneligRl?.label === "限流冷却",
      "全部候选档位不可用但存在限流冷却时应安全回落到限流冷却：" + JSON.stringify(rAllIneligRl));

    // 9. expires_at 过期（已过 now 或早于 taskReadyAt）：过滤后无 NaN/Infinity 并安全回落
    const rExpired = calc({
      targets: baseTargets,
      next_check_at: now + 60,
      tasks: [
        {id: "t-exp-now", status: "waiting", next_retry_at: null, expires_at: now - 5},
        {id: "t-exp-retry", status: "waiting", next_retry_at: now + 300, expires_at: now + 200},
      ],
    });
    assertNoBadNum(rExpired, "expired");
    ok(rExpired === null, "全部 waiting 已过期或早于退避就绪时刻时应安全回落 null：" + JSON.stringify(rExpired));

    // 10. needs_reconcile 阻断（含截断外 has_reconcile_block=true 与 tasks 中 needs_reconcile）：返回待核对阻断且无倒计时；lease_frozen 优先
    const rRecFlag = calc({
      targets: baseTargets,
      has_reconcile_block: true, has_reconcile_attention: true,
      next_check_at: now + 60,
      tasks: [{id: "t-ready", status: "waiting", next_retry_at: null}],
    });
    assertNoBadNum(rRecFlag, "reconcile-flag");
    ok(rRecFlag?.targetAt === null && rRecFlag?.kind === "reconcile" && rRecFlag?.label === "需确认",
      "has_reconcile_block=true 时应返回需确认阻断且不显示倒计时：" + JSON.stringify(rRecFlag));

    const rRecTask = calc({
      has_reconcile_block: true, has_reconcile_attention: true,
      targets: baseTargets,
      next_check_at: now + 60,
      tasks: [
        {id: "t-rec", status: "needs_reconcile"},
        {id: "t-ready", status: "waiting", next_retry_at: null},
      ],
    });
    assertNoBadNum(rRecTask, "reconcile-task");
    ok(rRecTask?.targetAt === null && rRecTask?.kind === "reconcile",
      "存在 needs_reconcile 任务时应返回待核对阻断且不显示倒计时：" + JSON.stringify(rRecTask));

    const rFrozenFirst = calc({
      targets: baseTargets,
      lease_frozen: true,
      has_reconcile_block: true, has_reconcile_attention: true,
      tasks: [{id: "t-rec", status: "needs_reconcile"}],
    });
    ok(rFrozenFirst?.kind === "frozen" && rFrozenFirst?.targetAt === null,
      "切主冻结应优先于待核对阻断：" + JSON.stringify(rFrozenFirst));

    // 11. P2-2 倒计时归零文案：非「下次试抢」标签归零显示「冷却已结束，即将试抢」，避免「限流冷却：即将执行」
    const cdRlZero = run(C, `colabGrabCountdownText("限流冷却", ${now - 1}, ${now})`);
    const cdTierZero = run(C, `colabGrabCountdownText("档位冷却", ${now}, ${now})`);
    const cdNextZero = run(C, `colabGrabCountdownText("下次试抢", ${now}, ${now})`);
    ok(cdRlZero === "冷却已结束，即将试抢", "限流冷却归零应显示「冷却已结束，即将试抢」：" + cdRlZero);
    ok(cdTierZero === "冷却已结束，即将试抢", "档位冷却归零应显示「冷却已结束，即将试抢」：" + cdTierZero);
    ok(cdNextZero === "下次试抢：即将执行", "下次试抢归零应保持「下次试抢：即将执行」：" + cdNextZero);
  });
  t("overview", "#1208/#1283 侧边栏与页内导航「Colab池」统一、默认守候不限回显与 412 冷却 30s 倒计时对齐", () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", me: bossMe});
    C.RR = RR;

    // 1. 侧边栏、窄屏底栏、页面标题、面包屑、总览跳转与旧路由重定向均统一为「Colab池」且无「Colab池池」
    const sideHtml = el(C, "side").innerHTML;
    has(sideHtml, 'href="#/colab"');
    has(sideHtml, ">Colab池<", "侧边栏入口名称应统一为「Colab池」");
    ok(!sideHtml.includes("Colab池池") && !sideHtml.includes("Colab 池池"), "不得误改出重字");
    const hColab = page(C, "#/colab");
    clean(hColab, "#1208 Colab池页");
    ok(run(C, 'TOP_TITLE') === "Colab池", "页标题 TOP_TITLE 应为「Colab池」");
    ok(run(C, 'tabbarCatalog(route()).find(x => x.id === "colab")?.tbLabel') === "Colab池", "窄屏底栏标签应为「Colab池」");
    const crumbs = run(C, 'hostBackCrumbs(D.hosts.find(isEphemeralHost) || {id: "colab-t4-01", ephemeral: true, caps: {source: "ephemeral"}})');
    ok(crumbs?.[0]?.label === "Colab池" && crumbs?.[0]?.href === "#/colab", "临时主机面包屑应指向「Colab池」(#/colab)");
    const hHome = page(C, "#/");
    has(hHome, 'href="#/colab">Colab池', "总览算力池条跳转链接应显示「Colab池」");
    page(C, "#/hosts/colab");
    ok(C.location.hash === "#/colab" && run(C, 'route().kind === "colab" && TOP_TITLE === "Colab池"'), "旧路由 #/hosts/colab 仍应重定向至 #/colab 且页标题为「Colab池」");

    // 2. 无 settings 字段时 colabGrabProgressOf 与 colabGrabSyncCfg 均默认无限守候（null / "0"）
    ok(run(C, 'colabGrabProgressOf({}).settings.default_wait_h === null'), "降级 grab_progress 的默认守候应为 null");
    ok(run(C, 'colabGrabSyncCfg({}).default_wait_h === "0"'), "无配置时抽屉默认守候回显应为 \"0\"");

    // 3. 全档 412 冷却 30s：next_check_at 对齐最早冷却到期时刻，colabGrabNextInfo 与后端 1:1 一致；429 限流优先
    const now = snap.generated;
    const baseTargets = [{accel: "A100", high_mem: true}, {accel: "L4", high_mem: false}];
    const rCool30 = run(C, `colabGrabNextInfo(${JSON.stringify({
      targets: baseTargets,
      next_check_at: now + 30,
      tier_cool: {"A100:hm": now + 30, "L4:std": now + 45},
      tasks: [{id: "t1", status: "waiting", next_retry_at: null, expires_at: null}],
    })}, ${now})`);
    ok(rCool30?.targetAt === now + 30 && rCool30?.kind === "tier" && rCool30?.label === "档位冷却中",
      "全档 412 冷却对齐 30s 时应标「档位冷却中」且目标时刻严格等于 now+30：" + JSON.stringify(rCool30));
    const rRl = run(C, `colabGrabNextInfo(${JSON.stringify({
      targets: baseTargets,
      next_check_at: now + 30,
      rate_limit_until: now + 120,
      tier_cool: {"A100:hm": now + 30, "L4:std": now + 45},
      tasks: [{id: "t1", status: "waiting", next_retry_at: now + 120, expires_at: null}],
    })}, ${now})`);
    ok(rRl?.targetAt === now + 120 && rRl?.label === "限流冷却",
      "429 限流冷却必须优先于 30s 档位冷却：" + JSON.stringify(rRl));
  });

  t("overview", "#1213 Colab 共享池池主未配手机推送引导：展示/跳转/暂不提示持久化收起、已配/单人池/普通成员静默、多共享池不重复", () => {
    const mkSnap = pools => ({...JSON.parse(JSON.stringify(OVEPH)), colab_pools: pools});
    const basePool = {
      pool_id: "colab:boss", owner: "boss", label: "课题组共享池",
      members: ["boss", "amy"], shared: true, is_owner: true,
      max_concurrent: 2, gpu_order: ["A100"], high_mem: false,
      provider_online: true, active_leases: 0, waiting: [], waiting_total: 0,
      job_counts: {queued: 0, running: 0, stopping: 0, done: 0, failed: 0, verify: 0},
      cu_summary: {total_cu: 0, by_user: {}, rows: []},
      member_stats: [{user: "boss", role: "owner", cu_total: 0, running: 0, queued: 0}, {user: "amy", role: "member", cu_total: 0, running: 0, queued: 0}],
    };
    const meNoPush = {...ADMIN_ME, name: "boss", push_configured: false, push: {set: false}};
    const meHasPush = {...ADMIN_ME, name: "boss", push_configured: true, push: {set: true, kind: "bark", target: "Bark · abc…xyz"}};

    // 1. 未配推送 + 共享池池主：展示 1 条轻提示条、一步直达 #/me/push、点「暂不提示」写 localStorage 并立即收起
    const C1 = mkCtx(ovSrc, mkSnap([basePool]), {hash: "#/colab", filename: "overview.js", me: meNoPush});
    C1.RR = RR;
    const h1 = page(C1, "#/colab");
    clean(h1, "#1213 共享池池主未配推送");
    has(h1, 'data-push-rec="colab_shared_owner"', "共享池池主未配推送应展示轻提示条");
    has(h1, 'href="#/me/push"', "应提供一步直达 #/me/push 的配置按钮");
    has(h1, "去配手机推送 →");
    has(h1, 'data-push-rec-dismiss="colab_shared_owner"');
    // 点击「暂不提示」：持久化 localStorage 并原地收起
    const disBtn = {dataset: {pushRecDismiss: "colab_shared_owner"}, tagName: "BUTTON", getAttribute: k => k === "data-push-rec-dismiss" ? "colab_shared_owner" : null, closest: q => q === "[data-push-rec-dismiss]" ? disBtn : null};
    ctx.fire(C1, "click", disBtn);
    ok(C1.localStorage.getItem("labmon_push_dismiss_colab_shared_owner") === "1", "点击暂不提示应持久化至 localStorage");
    ok(!el(C1, "view").innerHTML.includes('data-push-rec="colab_shared_owner"'), "点击暂不提示后应立即从当前视图收起");
    // 模拟刷新页面（新上下文继承同一 localStorage）：保持静默不复现
    const C1Reload = mkCtx(ovSrc, mkSnap([basePool]), {hash: "#/colab", filename: "overview.js", me: meNoPush});
    C1Reload.RR = RR;
    C1Reload.localStorage.setItem("labmon_push_dismiss_colab_shared_owner", "1");
    ok(!page(C1Reload, "#/colab").includes('data-push-rec="colab_shared_owner"'), "刷新后已暂不提示的 scene 应继续保持静默");

    // 2. 已配推送池主（含仅 push_configured: true 与 syncMyPush 实时更新）：静默不渲染
    const C2 = mkCtx(ovSrc, mkSnap([basePool]), {hash: "#/colab", filename: "overview.js", me: meHasPush});
    C2.RR = RR;
    ok(!page(C2, "#/colab").includes('data-push-rec='), "已配手机推送池主必须静默不渲染");
    const C2Sync = mkCtx(ovSrc, mkSnap([basePool]), {hash: "#/colab", filename: "overview.js", me: meNoPush});
    C2Sync.RR = RR;
    has(page(C2Sync, "#/colab"), 'data-push-rec="colab_shared_owner"');
    run(C2Sync, 'syncMyPush({set: true, kind: "bark", target: "Bark · x"}); render(false);');
    ok(!el(C2Sync, "view").innerHTML.includes('data-push-rec='), "配完推送经 syncMyPush 同步后应立即静默");

    // 3. 单人池池主：静默不渲染
    const soloPool = {...basePool, members: ["boss"], shared: false, member_stats: [{user: "boss", role: "owner", cu_total: 0, running: 0, queued: 0}]};
    const C3 = mkCtx(ovSrc, mkSnap([soloPool]), {hash: "#/colab", filename: "overview.js", me: meNoPush});
    C3.RR = RR;
    ok(!page(C3, "#/colab").includes('data-push-rec='), "单人自用池不应展示共享池推送提醒");

    // 4. 共享池普通成员（is_owner=false）：静默不渲染
    const memberPool = {...basePool, is_owner: false};
    const meMember = {...ctx.USER_ME, name: "amy", push_configured: false, push: {set: false}};
    const C4 = mkCtx(ovSrc, mkSnap([memberPool]), {hash: "#/colab", filename: "overview.js", me: meMember});
    C4.RR = RR;
    ok(!page(C4, "#/colab").includes('data-push-rec='), "共享池普通成员不应展示池主推送提醒");

    // 5. 多共享池池主：仅渲染 1 条，绝不重复刷屏
    const pool2 = {...basePool, pool_id: "colab:boss2", label: "课题组共享池 2"};
    const C5 = mkCtx(ovSrc, mkSnap([basePool, pool2]), {hash: "#/colab", filename: "overview.js", me: meNoPush});
    C5.RR = RR;
    const h5 = page(C5, "#/colab");
    const cnt = (h5.match(/data-push-rec="colab_shared_owner"/g) || []).length;
    ok(cnt === 1, "多共享池池主顶部应仅渲染 1 条引导条，实得 " + cnt);
  });

  ta("overview", "#1207 Colab 池成员调度权重、排队排位理由、现卡 ETA 推演、单人池折叠与普通成员脱敏隐私边界", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const now = snap.generated;
    const calls = [];
    const mkFakeFetch = curSnap => async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(curSnap)};
      if (u.endsWith("/host")) {
        return {ok: true, status: 200, json: async () => ({
          pool_id: "colab:boss", is_owner: true, targets: [{accel: "A100", high_mem: true}],
          provider: {online: true, reconciled: true, configured: true},
          grab: {explicit_targets: false, settings: {interval_s: 30, default_wait_h: null}, tasks: [], history: []},
        })};
      }
      if (u === "api/users") {
        return {ok: true, status: 200, json: async () => ({users: [{name: "boss"}, {name: "amy"}, {name: "bob"}, {name: "carol"}]})};
      }
      return {ok: true, status: 200, json: async () => ({ok: true, pool: {pool_id: "colab:boss"}})};
    };

    // 1. 池主视角：主卡排队表严格按服务端顺序渲染排位/理由/ETA，并展示多人池自定义权重与近 7 天窗口 CU
    const bossMe = {...ADMIN_ME, name: "boss", own: ["proj-a", "proj-b"], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: mkFakeFetch(snap), me: bossMe});
    C.RR = RR;
    const hMain = page(C, "#/colab");
    clean(hMain, "#1207 池主主卡");
    has(hMain, "久等保护", "wait_s >= 1800 的任务应展示久等保护徽标");
    has(hMain, "公平排位", "多人竞争任务应展示公平排位徽标");
    has(hMain, "即将上卡", "locked 启动预留任务应优先展示即将上卡");
    has(hMain, "等抢卡", "waiting_grab 任务必须明确展示等抢卡");
    const mismatchCell = run(C, 'colabWaitingEtaCell({eta_state:"waiting_grab", idle_model_mismatch:true}, 0)');
    has(mismatchCell, "等匹配卡", "空闲卡型号不符时显示等匹配卡");
    has(mismatchCell, "空闲卡型号不符", "提示说明等待原因");
    has(hMain, "约 ", "eta_rough=true 时必须标注粗估前缀「约 」");
    has(hMain, "· A100", "estimated 带 est_accel 时应展示预计卡型");
    has(hMain, "×2", "多人池主卡成员用量应展示自定义权重 ×2");
    has(hMain, "×0.5", "多人池主卡成员用量应展示自定义权重 ×0.5");
    ok(!hMain.includes("NaN") && !hMain.includes("undefined"), "主卡排队表绝不得含 NaN/undefined");
    // 顺序严格与服务端一致：eval_grid_01(101) -> ablation_seed3(102) -> ablation_seed4(103) -> h100_probe(104)
    const tblStart = hMain.indexOf('<table class="waittbl');
    ok(tblStart >= 0, "主卡应渲染排队表 waittbl");
    const waitTblHtml = hMain.slice(tblStart);
    const i101 = waitTblHtml.indexOf('data-mk="w:colab:colab:boss:101"');
    const i102 = waitTblHtml.indexOf('data-mk="w:colab:colab:boss:102"');
    const i103 = waitTblHtml.indexOf('data-mk="w:colab:colab:boss:103"');
    const i104 = waitTblHtml.indexOf('data-mk="w:colab:colab:boss:104"');
    ok(i101 > 0 && i101 < i102 && i102 < i103 && i103 < i104, `排队列表必须严格保持服务端顺序，禁止前端重排: ${JSON.stringify([i101, i102, i103, i104])}`);
    // #2135：Colab「排队与申请中」行展示紧凑目标卡型短标（含多档去重、空交集警示、匿名他人行及手机端折行）
    has(waitTblHtml.slice(i101, i102), 'colab-wait-gpu num" data-tip="L4">L4</span>', "排队行 101 应显示 L4 短标");
    has(waitTblHtml.slice(i102, i103), 'colab-wait-gpu num" data-tip="A100 (高内存)">A100</span>', "排队行 102 高内存单档短标应为 A100 且悬停标明高内存");
    has(waitTblHtml.slice(i104), 'colab-wait-gpu num" data-tip="H100">H100</span>', "排队行 104 应显示 H100 短标");
    ok(run(C, 'colabWaitingGpuBadge({targets:[{accel:"A100",high_mem:true},{accel:"A100",high_mem:false}]})').includes(">A100</span>"), "同型号高低内存应去重为 A100");
    const multiGpuTag = run(C, 'colabWaitingGpuBadge({targets:[{accel:"A100",high_mem:true},{accel:"L4",high_mem:false}]})');
    has(multiGpuTag, ">A100/L4</span>", "双档位应精简为 A100/L4");
    has(multiGpuTag, 'data-tip="A100(高内存) → L4"', "多档位悬停应展示完整顺位与高内存");
    has(run(C, 'colabWaitingGpuBadge({targets:[{accel:"A100"},{accel:"L4"},{accel:"T4"}]})'), ">A100/L4+1</span>", "超两档应紧凑折叠为 +N");
    has(run(C, 'colabWaitingGpuBadge({targets:[]})'), 'badge b-warn w-cap colab-wait-gpu" data-tip="无匹配档位">无匹配档位</span>', "空交集 targets:[] 应标警示无匹配档位");
    ok(run(C, 'colabWaitingGpuBadge({accel:null})') === "", "无卡型信息时不编造假短标");
    const anonGpuRow = run(C, 'waitTaskCell({colab_wait:true, other:true, person:"amy", gpu_n:1, targets:[{accel:"A100",high_mem:false},{accel:"L4",high_mem:false}]})');
    has(anonGpuRow, '<div class="w-task"><div class="w-task-main">', "匿名行应包 w-task-main 以支持手机端折行防溢出");
    has(anonGpuRow, ">A100/L4</span>", "匿名行应公开纯硬件卡型短标");
    const nonColabRow = run(C, 'waitTaskCell({colab_wait:false, project:"proj-a", name:"j1", gpu_n:1, accel:"A100"})');
    ok(!nonColabRow.includes("colab-wait-gpu"), "非 Colab 排队行不受影响");
    const ovCssGpu = require("fs").readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCssGpu, ".colab-wait-gpu { white-space: nowrap; flex-shrink: 0; max-width: 100%;", "卡型短标应防折断且限制最大宽度防溢出");

    // 2. 成员与邀请抽屉（池主多人池）：回显权重、近 7 天窗口 CU（非累计 cu_total）、校验非法值、支持恢复均分、留空默认 1、仅提交权重不碰池基础设置
    run(C, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 15));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#1207 多人池成员与权重抽屉");
    has(hEdit, 'data-colab-weights="1"', "多人池成员抽屉必须展示成员调度权重区块");
    has(hEdit, 'data-ced="pwe" data-u="boss"', "应渲染 boss 步进胶囊");
    has(hEdit, ">×2</button>", "应回显 boss 权重 ×2");
    has(hEdit, 'data-ced="pwe" data-u="amy"', "应渲染 amy 步进胶囊");
    has(hEdit, ">×1</button>", "应回显 amy 默认权重 ×1");
    has(hEdit, 'data-ced="pwe" data-u="bob"', "应渲染 bob 步进胶囊");
    has(hEdit, ">×0.5</button>", "应回显 bob 权重 ×0.5");
    has(hEdit, 'data-ced="pwd" data-u="amy"', "应提供 − 步进按钮");
    has(hEdit, 'data-ced="pwu" data-u="amy"', "应提供 + 步进按钮");
    // 步进调整：点 + 把 amy 从 1 调至 1.5，再点 − 退回 1
    run(C, 'colabEditAct("pwu", {u: "amy"})');
    ok(run(C, 'CED.form.weights.amy') === "1.5", "点 + 应将 amy 权重步进至 1.5");
    run(C, 'colabEditAct("pwd", {u: "amy"})');
    ok(run(C, 'CED.form.weights.amy') === "1", "点 − 应将 amy 权重步进回 1");
    // 点数值进入内联编辑，非法输入拦截，合法输入回车提交
    run(C, 'colabEditAct("pwe", {u: "amy"})');
    has(el(C, "drwp").innerHTML, 'data-cedwin="amy"', "点击 ×w 应展开内联输入框");
    run(C, 'colabWeightCommit("amy", "0")');
    ok(run(C, 'Boolean(CED.err && CED.err.includes("权重")) && CED.form.editW === null'), "内联非法权重 0 必须拦截报错");
    run(C, 'CED.err = null; colabEditAct("pwe", {u: "amy"}); colabWeightCommit("amy", "×2.5")');
    ok(run(C, 'CED.form.weights.amy === "2.5"'), "内联输入合法值应支持前缀 × 并写回草稿");
    run(C, 'CED.form.weights.amy = "1";');
    has(hEdit, "近 7 天 12.4 CU", "应展示近 7 天窗口 CU（12.4），不得混用累计 cu_total（42.5）");
    has(hEdit, "近 7 天 6.8 CU");
    has(hEdit, "近 7 天 1.5 CU");
    // 校验非法权重：0 / 1001 / 0.0001
    for (const badW of ["0", "-2", "1001", "0.0001"]) {
      run(C, `CED.form.weights.amy = ${JSON.stringify(badW)};`);
      await run(C, 'colabEditAct("save")');
      ok(run(C, 'Boolean(CED.err && CED.err.includes("权重"))'), `非法权重 ${badW} 必须拦截报错`);
    }
    ok(!calls.some(([u]) => u.endsWith("/config")), "校验失败不得发 /config 请求");
    // 发送邀请走独立即时操作，保存权重仅提交 member_weights（绝不含待确认邀请人 carol，也不碰任何池基础设置字段）
    run(C, 'colabEditUserPick("toggle", "carol"); CED.form.weights.amy = "3"; CED.form.weights.bob = ""; CED.form.weights.carol = "1.5"; CED.form.label = "严禁误覆盖";');
    await run(C, 'colabEditAct("send-invites")');
    await run(C, 'colabEditAct("save")');
    const addIdx = calls.findIndex(([u, b]) => u === "api/colab/pools/colab:boss/members/add" && b?.user === "carol");
    const cfgIdx = calls.findIndex(([u]) => u === "api/colab/pools/colab:boss/config");
    ok(addIdx >= 0 && cfgIdx > addIdx, "发邀请与保存权重应分别提交对应接口");
    const cfgBody = calls[cfgIdx][1];
    ok(Object.keys(cfgBody).length === 1 && "member_weights" in cfgBody,
      "成员抽屉保存权重严禁提交除 member_weights 外的任何池配置字段：" + JSON.stringify(cfgBody));
    const mwSent = cfgBody.member_weights;
    ok(mwSent && mwSent.boss === 2 && mwSent.amy === 3 && mwSent.bob === undefined && mwSent.carol === undefined,
      "提交的 member_weights 应省略留空/默认 1 与待确认邀请人，仅保留正式成员有效自定义权重：" + JSON.stringify(mwSent));
    // 一键恢复均分 -> 提交空对象 {}
    calls.length = 0;
    run(C, 'colabEditAct("w-reset")');
    await run(C, 'colabEditAct("save")');
    const resetCall = calls.find(([u]) => u === "api/colab/pools/colab:boss/config");
    ok(!!resetCall && JSON.stringify(resetCall[1]) === JSON.stringify({member_weights: {}}),
      "恢复均分保存应提交 member_weights: {}：" + JSON.stringify(resetCall));
    // 均分态实时输入联动：未失焦 input 时即同步预览图例标签（amy×2）、加权徽标与解除「恢复均分」按钮禁用；Escape 取消不污染正式草稿
    run(C, 'CED.form.editW = {user: "amy", val: "1"}');
    const eqSync = run(C, `(() => {
      const box = {innerHTML: ""}, badge = {textContent: "均分", className: "badge b-mute"}, reset = {disabled: true, setAttribute(){}}, pcts = {};
      const origQs = document.querySelector;
      document.querySelector = sel => {
        if (sel === '[data-colab-wbar="1"]') return box;
        if (sel === '[data-cedw-badge="1"]') return badge;
        if (sel === '[data-ced="w-reset"]') return reset;
        const m = sel.match(/data-cedw-pct="([^"]+)"/);
        if (m) return (pcts[m[1]] = pcts[m[1]] || {textContent: ""});
        return origQs.call(document, sel);
      };
      try {
        colabEditWeightInput({dataset: {cedwin: "amy"}, value: "2"}, false);
        const s1 = {bar: box.innerHTML, badge: badge.textContent, dis: reset.disabled, formal: CED.form.weights.amy};
        colabEditWeightInput({dataset: {cedwin: "amy"}, value: "1"}, false);
        const s2 = {bar: box.innerHTML, badge: badge.textContent, dis: reset.disabled, formal: CED.form.weights.amy};
        colabEditWeightInput({dataset: {cedwin: "amy"}, value: "4"}, false);
        colabWeightCancel();
        const afterCancel = {editW: CED.form.editW, formal: CED.form.weights.amy};
        return {s1, s2, afterCancel};
      } finally { document.querySelector = origQs; }
    })()`);
    ok(eqSync.s1.bar.includes("<b>amy</b>") && eqSync.s1.bar.includes("×2") && eqSync.s1.badge === "加权分配" && eqSync.s1.dis === false && eqSync.s1.formal === "1",
      "实时输入权重为 2 时应仅预览更新份额条/徽标/按钮，不改写正式草稿：" + JSON.stringify(eqSync.s1));
    ok(eqSync.s2.bar.includes("×1") && eqSync.s2.badge === "均分" && eqSync.s2.dis === true,
      "全部改回 1 时应恢复均分徽标并重新禁用恢复均分按钮：" + JSON.stringify(eqSync.s2));
    ok(eqSync.afterCancel.editW === null && eqSync.afterCancel.formal === "1",
      "按 Escape 取消内联编辑后必须保留原正式权重：" + JSON.stringify(eqSync.afterCancel));

    // 3. 单人池隐藏成员权重区块（零打扰）
    const soloSnap = JSON.parse(JSON.stringify(snap));
    soloSnap.colab_pools = [{...snap.colab_pools[1], is_owner: true}];
    const CS = mkCtx(ovSrc, soloSnap, {hash: "#/colab", filename: "overview.js", fetch: mkFakeFetch(soloSnap), me: {...ctx.USER_ME, name: "amy", own: ["proj-a"]}});
    CS.RR = RR;
    run(CS, 'nav("#/colab/edit/colab%3Aamy")');
    await new Promise(r => setTimeout(r, 15));
    const hSoloEdit = el(CS, "drwp").innerHTML;
    clean(hSoloEdit, "#1207 单人池编辑抽屉");
    ok(!hSoloEdit.includes('data-colab-weights="1"'), "单人池编辑抽屉必须隐藏成员调度权重区块");

    // 4. 非池主管理员（#1750 PR-1/PR-2：池管理仅归池主，非池主管理员不得外露「成员」写入口或代改权重）
    calls.length = 0;
    const admMemberSnap = JSON.parse(JSON.stringify(snap));
    admMemberSnap.colab_pools = [{...snap.colab_pools[0], is_owner: false, viewer_role: "admin", actions: {}}];
    const admMemberMe = {...ADMIN_ME, name: "amy", role: "admin", admin: true, write: true, scopes: ["read", "project", "admin"], own: ["proj-a"]};
    const CA = mkCtx(ovSrc, admMemberSnap, {hash: "#/colab", filename: "overview.js", fetch: mkFakeFetch(admMemberSnap), me: admMemberMe});
    CA.RR = RR;
    const hAdmCard = page(CA, "#/colab");
    const admActs = (hAdmCard.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    ok(!admActs.includes('data-drw="#/colab/edit/colab%3Aboss/members"'), "非池主管理员顶栏不得外露「成员」管理按钮");
    has(hAdmCard, 'data-popmenu="colab-pool-more"', "非池主管理员池头应保留「更多 ▾」");
    run(CA, 'popToggle("menu:colab-pool-more", "colab:boss", {route: location.hash}); render(false);');
    const hAdmMore = el(CA, "view").innerHTML;
    ok(!hAdmMore.includes(">编辑权重<") && !hAdmMore.includes("调整本池成员调度权重"), "更多菜单不得出现「编辑权重」");
    has(hAdmMore, ">池详情<", "非池主管理员「更多 ▾」应保留只读「池详情」");
    run(CA, 'popClose(); render(false);');
    run(CA, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hAdmSettings = el(CA, "drwp").innerHTML;
    clean(hAdmSettings, "#1207 非池主管理员综合详情抽屉无成员/权重编辑区");
    ok(!hAdmSettings.includes('data-colab-mem-sec="1"') && !hAdmSettings.includes('data-colab-weights="1"') && !hAdmSettings.includes("保存成员权重"),
      "非池主管理员综合 settings 抽屉不得渲染成员或权重编辑区");
    ok(!run(CA, 'colabCanManageWeights(D.colab_pools.find(x => x.pool_id === "colab:boss"))'), "非池主管理员不得拥有权重修改权限");
    ok(!calls.some(([u]) => u.endsWith("/config") || u.endsWith("/grab/settings") || u.includes("/members/") || u === "api/ephemeral/colab"),
      "非池主管理员不得触发配置/权重/抢卡/成员/订阅写接口");

    // 5. 普通成员视图：他人排队行严格脱敏（无项目链接、无操作按钮、不落入队列受阻）+ 其余枚举态（direct / fifo / blocked / 未知时长 / XSS 转义）
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = [{
      ...snap.colab_pools[0],
      is_owner: false, actions: {}, viewer_role: "member",
      waiting_total: 5,
      waiting: [
        {
          job_id: 201, project: null, queue: null, name: null, user: "bob",
          status: "queued", state: "wait", locked: false, lock_reason: null,
          pool_id: "colab:boss", pool_label: "课题组 A100 共享 Colab 池", pool_rank: 1,
          fair_rank: 1, rank_reason: "direct", member_cu_7d: 1.5, member_weight: 0.5, wait_s: 120,
          eta_state: "estimated", est_start_ts: now + 300, est_end_ts: null,
          est_slot_host_id: "colab-a100-hot", est_accel: "A100", eta_rough: true,
          gpu_n: 1, accel: "A100", high_mem: false, since: now - 120, why: "等待可用 Colab 槽位",
        },
        {
          job_id: 202, project: "proj-a", queue: "colab.txt", name: "amy_own_job", user: "amy",
          actions: {move: {allowed: true, visible: true}, remove: {allowed: true, visible: true, confirm: true}},
          status: "queued", state: "wait", locked: false, lock_reason: null,
          pool_id: "colab:boss", pool_label: "课题组 A100 共享 Colab 池", pool_rank: 2,
          fair_rank: 2, rank_reason: "fifo", member_cu_7d: 6.8, member_weight: 1.0, wait_s: 60,
          eta_state: "waiting_grab", est_start_ts: null, est_end_ts: null,
          est_slot_host_id: null, est_accel: null, eta_rough: false,
          gpu_n: 1, accel: "L4", high_mem: false, since: now - 60, why: "正在自动巡检可用 Colab 实例",
        },
        {
          job_id: 203, project: null, queue: null, name: null, user: "boss" + BAD,
          status: "queued", state: "wait", locked: false, lock_reason: null,
          pool_id: "colab:boss", pool_label: "课题组 A100 共享 Colab 池", pool_rank: 3,
          fair_rank: null, rank_reason: null, member_cu_7d: 12.4, member_weight: 2.0, wait_s: 30,
          eta_state: "blocked", est_start_ts: null, est_end_ts: null,
          est_slot_host_id: null, est_accel: "T4" + BAD, eta_rough: false,
          gpu_n: 1, accel: "T4", high_mem: false, since: now - 30, why: "依赖未完成" + BAD,
        },
      ],
    }];
    const memMe = {...ctx.USER_ME, name: "amy", role: "user", admin: false, write: true, own: ["proj-a"], scopes: ["read", "project"]};
    const CM = mkCtx(ovSrc, memSnap, {hash: "#/colab", filename: "overview.js", fetch: mkFakeFetch(memSnap), me: memMe});
    CM.RR = RR;
    const hMem = page(CM, "#/colab");
    clean(hMem, "#1207 普通成员脱敏视图与 XSS 转义");
    ok(!hMem.includes("队列受阻"), "普通成员视图中他人脱敏行（name=null）不得落入「队列受阻」表");
    has(hMem, "bob · 排队", "他人脱敏行应复用 otherJobLabel 展示脱敏占位");
    has(hMem, "空闲直跑", "direct 理由应显示「空闲直跑」");
    has(hMem, "同额先到", "fifo 理由应显示「同额先到」");
    has(hMem, "暂不推演", "blocked 项应显示「暂不推演」");
    has(hMem, "amy_own_job", "本人任务行应正常展示");
    has(hMem, 'data-job="amy_own_job"', "本人任务行应保留置顶/取消操作按钮");
    ok(!hMem.includes('data-jid="201"') && !hMem.includes('data-jid="203"'), "他人脱敏行严禁渲染任何操作按钮");
    ok(!hMem.includes("#/p/null") && !hMem.includes("log-tail?project=null"), "他人脱敏行严禁拼接空项目链接或尾日志链接");
    // 普通成员打开抽屉：权重仅只读，无保存按钮
    run(CM, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hMemDrw = el(CM, "drwp").innerHTML;
    clean(hMemDrw, "#1207 普通成员只读池详情抽屉");
    has(hMemDrw, 'data-colab-weights="1"');
    ok(!hMemDrw.includes("保存成员权重") && !hMemDrw.includes("保存设置"), "普通成员抽屉不得显示保存按钮");
  });

  ta("overview", "#1211 Colab 池并发上限自适应探测、detected_cap=0、session_cap 提示、首枪立即申请与权限边界", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const now = snap.generated;
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(snap)};
      if (u.endsWith("/host")) {
        return {ok: true, status: 200, json: async () => ({
          pool_id: "colab:boss", is_owner: true, targets: [{accel: "A100", high_mem: true}],
          provider: {online: true, reconciled: true, configured: true},
          grab: {explicit_targets: false, settings: {interval_s: 30, default_wait_h: null}, tasks: [], history: []},
        })};
      }
      if (u === "api/users") return {ok: true, status: 200, json: async () => ({users: [{name: "boss"}, {name: "amy"}, {name: "bob"}]})};
      return {ok: true, status: 200, json: async () => ({ok: true, pool: {pool_id: "colab:boss"}})};
    };
    const bossMe = {...ADMIN_ME, name: "boss", own: ["proj-a", "proj-b"], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. 唯一并发摘要函数 colabConcurrencySummary 统一自动探测（含 detected_cap === 0 与历史 manual 脏值）
    const sum = p => run(C, `colabConcurrencySummary(${JSON.stringify(p)}, ${now})`);
    const sAutoInit = sum({max_concurrent: 5, effective_cap: 5, detected_cap: null, detected_cap_at: null, next_probe_at: null});
    ok(sAutoInit.text === "自动探测 · 安全上限 5 张" && sAutoInit.effCap === 5 && !sAutoInit.hasDetected, "auto 未探测：" + JSON.stringify(sAutoInit));
    const sAutoDet = sum({max_concurrent: 5, effective_cap: 2, detected_cap: 2, detected_cap_at: now - 300, next_probe_at: now + 900});
    ok(sAutoDet.text === "当前探测账号并发上限约 2 张 · 最早约 15 分钟后再探" && sAutoDet.effCap === 2, "auto 已探测未到期：" + JSON.stringify(sAutoDet));
    const sAutoDue = sum({max_concurrent: 5, effective_cap: 2, detected_cap: 2, detected_cap_at: now - 2000, next_probe_at: now - 10});
    ok(sAutoDue.text === "当前探测账号并发上限约 2 张 · 有额外排队时再探", "auto 已探测窗口到期：" + JSON.stringify(sAutoDue));
    const sLegacy = sum({concurrency_mode: "manual", max_concurrent: 3, effective_cap: 2, detected_cap: 2, detected_cap_at: now - 60, next_probe_at: now + 1740});
    ok(sLegacy.text === "当前探测账号并发上限约 2 张 · 最早约 29 分钟后再探" && !sLegacy.text.includes("手动封顶"),
      "历史 manual 脏值也必须按自动探测渲染：" + JSON.stringify(sLegacy));
    const sZero = sum({max_concurrent: 5, effective_cap: 5, detected_cap: 0, detected_cap_at: now - 15, next_probe_at: now + 45});
    ok(sZero.hasDetected === true && sZero.detected === 0 && sZero.text === "账号会话已满，可能有池外会话占用，稍后重试",
      "detected_cap === 0 必须按已探测零卡处理，严禁真值误判：" + JSON.stringify(sZero));

    // 2. 主卡与总览算力池条统一使用 effective_cap 作为分母，并展示探测提示与 session_cap 原因
    const hColab = page(C, "#/colab");
    const hColabSh = page(C, "#/colab/shared");
    const hColabCarol = page(C, "#/colab/shared/colab%3Acarol");
    clean(hColab, "#1211 #/colab 主卡并发探测与 session_cap");
    clean(hColabSh, "#1211 #/colab/shared 共享池并发探测");
    clean(hColabCarol, "#1211 #/colab/shared/colab:carol 共享池并发探测");
    has(hColab, "当前探测账号并发上限约 2 张 · 最早约 20 分钟后再探", "colab:boss 副行应展示探测上限与最早再探时间");
    has(hColabSh, "自动探测 · 安全上限 1 张", "colab:amy 应统一展示自动探测上限提示");
    ok(!hColabSh.includes("手动封顶"), "共享池卡片不得再展示手动封顶");
    has(hColabCarol, "账号会话已满，可能有池外会话占用，稍后重试", "colab:carol detected_cap=0 应展示账号会话已满提示");
    has(hColabCarol, ">账号并发已满</span>", "session_cap 抢卡任务应展示「账号并发已满」清晰标签");
    const hHome = page(C, "#/");
    has(hHome, "活跃 2/2 张", "总览 .hpool-strip 也必须统一使用 effective_cap=2");

    // 3. 抢卡进度与 colabGrabNextInfo：首枪立即申请、无等待不残留假倒计时、离线与 session_cap 零假倒计时
    const nextOf = (gp, pool = null) => run(C, `colabGrabNextInfo(${JSON.stringify(gp)}, ${now}, ${JSON.stringify(pool)})`);
    const baseT = [{accel: "A100", high_mem: true}];
    const rImm = nextOf({
      targets: baseT, next_check_at: now,
      tasks: [{id: "t-new", status: "waiting", try_count: 0, next_retry_at: null}],
    }, {provider_online: true});
    ok(rImm?.kind === "immediate" && rImm?.targetAt === null && rImm?.text === "即将立即申请",
      "try_count=0 且后端返回当前时刻时应直出「即将立即申请」且无假倒计时：" + JSON.stringify(rImm));
    const immHtml = run(C, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true,
      grab_progress:{active:true, next_check_at:${now}, targets:[{accel:"L4"},{accel:"A100"},{accel:"T4"}], tasks:[{id:"t-new",status:"waiting",try_count:0,targets:[{accel:"A100"}]}]}}, ${now})`);
    has(immHtml, 'data-cgrab-cd="0"', "首枪就绪也应挂到秒钟");
    has(immHtml, "data-cgrab-wait", "首枪就绪应补读概览");
    const immBadgeM = immHtml.match(/data-help="colab_grab_progress"[\s\S]*?<span class="badge b-mute tag-sm"([^>]*)>([^<]*)<\/span>/);
    ok(immBadgeM && immBadgeM[2] === "A100", "单任务指定 A100 时顶栏灰胶囊文字应直接显示 A100：" + (immBadgeM && immBadgeM[2]));
    ok(immBadgeM && immBadgeM[1].includes("池默认：L4 → A100 → T4"), "单任务顺位与池默认不同时 tooltip 应注明池默认顺序");
    has(immHtml, 'data-help="colab_grab_progress"', "主卡自动抢卡进度应挂载 colab_grab_progress");
    const multiHtml = run(C, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true,
      grab_progress:{active:true, next_check_at:${now + 30}, tier_cool:{"A100:std":${now + 30},"L4:std":${now + 45}}, ineligible_tiers:{"T4:std":true},
        targets:[{accel:"L4"},{accel:"A100"},{accel:"T4"}],
        tasks:[{id:"t1",status:"waiting",try_count:1,targets:[{accel:"A100"},{accel:"T4"}]},{id:"t2",status:"waiting",try_count:1,targets:[{accel:"L4"}]}]}}, ${now})`);
    has(multiHtml, ">多顺位<", "多任务不同顺位时顶栏灰胶囊应显示「多顺位」");
    has(multiHtml, "各任务分别指定机型", "多顺位 tooltip 应提示各任务分别指定机型");
    has(multiHtml, "档位冷却中", "全可用档位冷却时倒计时标签应显示「档位冷却中」");
    has(multiHtml, 'data-cgrab-kind="tier"', "档位冷却倒计时应透出 data-cgrab-kind=tier");
    has(multiHtml, "data-cgrab-wait", "有活跃待抢任务的档位冷却倒计时仍应挂 data-cgrab-wait 到期补读");
    has(multiHtml, `data-cgrab-cd="${now + 30}" data-cgrab-lbl="A100" data-cgrab-kind="cool_item" data-cgrab-wait>A100（剩 30 秒）</span>`,
      "档位冷却各档位应挂载实时倒计时节点且去掉多余的解除时刻");
    has(multiHtml, `data-cgrab-cd="${now + 45}" data-cgrab-lbl="L4" data-cgrab-kind="cool_item" data-cgrab-wait>L4（剩 45 秒）</span>`,
      "多档位冷却应各自独立倒计时");
    ok(!multiHtml.includes("解除）") && !multiHtml.includes("解除)") && !/（\d{2}:\d{2}）/.test(multiHtml),
      "档位冷却与同面板头部倒计时不应展示多余的绝对时刻尾巴：" + multiHtml);
    ok(run(C, `colabGrabCountdownText("A100", ${now}, ${now}, "cool_item")`) === "A100（冷却结束）",
      "档位冷却归零应显示自然结束文案「A100（冷却结束）」");
    ok(run(C, `colabGrabCountdownText("A100", ${now + 16}, ${now}, "cool_item")`) === "A100（剩 16 秒）",
      "档位冷却剩余秒数不应含解除时刻");
    {
      const enColab = JSON.parse(require("fs").readFileSync(path.join(__dirname, "../../../labmon/locales/en/colab.json"), "utf8"));
      ok(enColab.cd_fmt === "{label}: {rem}" && !enColab.cd_fmt.includes("{at}"), "英文 cd_fmt 不应含绝对时刻尾巴");
      ok(enColab.gp_cool_item === "{tier} ({rem} left)" && !enColab.gp_cool_item.includes("clears"), "英文 gp_cool_item 不应含 clears 时刻尾巴");
      ok(enColab.gp_cool_item_done === "{tier} (cooldown ended)", "英文 gp_cool_item_done 应清晰自然");
      const CEn = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
      const enHtml = run(CEn, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true,
        grab_progress:{active:true, next_check_at:${now + 30}, tier_cool:{"A100:std":${now + 16}},
          targets:[{accel:"A100"}], tasks:[{id:"t1",status:"waiting",try_count:1,targets:[{accel:"A100"}]}]}}, ${now})`);
      has(enHtml, "A100 (16s left)", "英文档位冷却应去掉 clears 时刻");
      ok(!enHtml.includes("clears") && !/\(\d{2}:\d{2}\)/.test(enHtml), "英文面板倒计时不应含多余绝对时刻尾巴：" + enHtml);
      ok(run(CEn, `colabGrabCountdownText("A100", ${now}, ${now}, "cool_item")`) === "A100 (cooldown ended)", "英文档位冷却归零应显示自然结束文案");
    }
    {
      // 模拟在线实时推进、独立归零、后台暂停、切回刷新、全部归零停表及切路由清理监听
      let tSec = 0, tickFn = null, cleared = 0, visAdds = 0, visRems = 0;
      const visHandlers = new Set();
      const mkCdEl = (at, lbl, kind, wait = false) => ({
        textContent: "",
        getAttribute: k => k === "data-cgrab-cd" ? String(at) : k === "data-cgrab-lbl" ? lbl : k === "data-cgrab-kind" ? kind : null,
        hasAttribute: k => k === "data-cgrab-wait" ? wait : false,
      });
      const CT = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", me: bossMe});
      CT.Date = class extends Date { static now() { return (10000 + tSec) * 1000; } };
      CT.setInterval = fn => { tickFn = fn; return 42; };
      CT.clearInterval = id => { if (id === 42) { cleared++; tickFn = null; } };
      const origAdd = CT.document.addEventListener.bind(CT.document);
      const origRem = CT.document.removeEventListener.bind(CT.document);
      CT.document.addEventListener = (type, fn, opts) => { if (type === "visibilitychange") { visAdds++; visHandlers.add(fn); } return origAdd(type, fn, opts); };
      CT.document.removeEventListener = (type, fn, opts) => { if (type === "visibilitychange") { visRems++; visHandlers.delete(fn); } return origRem(type, fn, opts); };
      const elA = mkCdEl(10016, "A100", "cool_item", false);
      const elL = mkCdEl(10020, "L4", "cool_item", false);
      let cdEls = [elA, elL];
      CT.document.querySelector = sel => sel === "[data-cgrab-cd]" ? (cdEls[0] || null) : null;
      CT.document.querySelectorAll = sel => sel === "[data-cgrab-cd]" ? cdEls : [];
      // 离线静态快照下不启动定时器
      {
        const COff = mkCtx(ovSrc, snap, {hash: "#/colab", protocol: "file:", filename: "overview.js", me: bossMe});
        let offInterval = 0, offVis = 0;
        COff.setInterval = () => { offInterval++; return 99; };
        const offAdd = COff.document.addEventListener.bind(COff.document);
        COff.document.addEventListener = (type, fn, opts) => { if (type === "visibilitychange") offVis++; return offAdd(type, fn, opts); };
        COff.document.querySelector = sel => sel === "[data-cgrab-cd]" ? elA : null;
        COff.document.querySelectorAll = sel => sel === "[data-cgrab-cd]" ? [elA] : [];
        run(COff, "colabGrabClockSync()");
        ok(run(COff, "COLAB_GRAB_CLOCK === null") && offInterval === 0 && offVis === 0, "离线快照不应启动倒计时定时器或挂监听");
      }
      // 在线启动后立即对齐首帧，推进秒数真实递减，单档归零先切换文案
      run(CT, "colabGrabClockSync()");
      ok(elA.textContent === "A100（剩 16 秒）" && elL.textContent === "L4（剩 20 秒）", "启动时应立即按当前时间刷新倒计时：" + elA.textContent + " / " + elL.textContent);
      ok(run(CT, "COLAB_GRAB_CLOCK === 42") && visAdds === 1, "在线存在活跃倒计时节点时应启动定时器与可见性监听");
      tSec = 1; tickFn();
      ok(elA.textContent === "A100（剩 15 秒）" && elL.textContent === "L4（剩 19 秒）", "推进 1 秒后秒数应真实递减");
      // 标签页隐藏暂停定时器，切回可见立即对齐当前时间并恢复
      CT.document.hidden = true;
      for (const fn of [...visHandlers]) fn();
      ok(run(CT, "COLAB_GRAB_CLOCK === null") && cleared === 1, "标签页隐藏时应暂停定时器");
      tSec = 16;
      CT.document.hidden = false;
      for (const fn of [...visHandlers]) fn();
      ok(elA.textContent === "A100（冷却结束）" && elL.textContent === "L4（剩 4 秒）", "切回可见应立即刷新：A100 归零、L4 剩 4 秒");
      ok(run(CT, "COLAB_GRAB_CLOCK === 42"), "仍有未归零节点时应恢复定时器");
      // 全部归零且无 data-cgrab-wait 时自动停表并移除监听
      tSec = 20; tickFn();
      ok(elA.textContent === "A100（冷却结束）" && elL.textContent === "L4（冷却结束）", "L4 归零后应切换自然结束文案");
      ok(run(CT, "COLAB_GRAB_CLOCK === null && COLAB_GRAB_CLOCK_VIS === null") && visRems === 1, "全部归零且无需补读时应停止定时器并移除监听");
      // 切路由清理定时器与监听
      cdEls = [mkCdEl(10060, "A100", "cool_item", false)];
      run(CT, "colabGrabClockSync()");
      ok(run(CT, "COLAB_GRAB_CLOCK === 42 && COLAB_GRAB_CLOCK_VIS !== null"), "新节点出现后应重新挂定时器与监听");
      CT.location.hash = "#/hosts";
      tickFn();
      ok(run(CT, "COLAB_GRAB_CLOCK === null && COLAB_GRAB_CLOCK_VIS === null") && visRems === 2, "切出 colab 路由时应清理定时器与可见性监听");
    }
    const idleCoolHtml = run(C, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true,
      grab_progress:{active:true, ineligible_tiers:{"T4:std":true}, tier_cool:{"L4:std":${now + 30}},
        targets:[{accel:"L4"},{accel:"A100"},{accel:"T4"}], tasks:[]}}, ${now})`);
    has(idleCoolHtml, "池默认：L4 → A100", "无活跃任务仅剩冷却时显示过滤不可用档位后的池默认顺位");
    ok(run(C, 'colabGrabTargetsText(_colabEffectiveTargets([{accel:"T4"}], {"T4:std":true}))') === "T4",
      "全部档位不可用时应回退原列表，不返回空串掩盖配置");
    // 单档 matched_target 直接显示机型（无「命中」或「顺位 1」），多档显示「顺位 N · 机型」
    const singleMatchTxt = run(C, '_colabTaskTargetsText({targets:[{accel:"A100"}], matched_target:{accel:"A100", tier:1}}, [{accel:"L4"},{accel:"A100"}], null, {useMatched:true})');
    ok(singleMatchTxt === "A100" && !singleMatchTxt.includes("命中") && !singleMatchTxt.includes("顺位"),
      "单档 matched_target 应直接显示 A100：" + singleMatchTxt);
    const multiMatchTxt = run(C, '_colabTaskTargetsText({targets:[{accel:"L4"},{accel:"A100"}], matched_target:{accel:"A100", tier:2}}, [{accel:"L4"}], null, {useMatched:true})');
    ok(multiMatchTxt === "顺位 2 · A100" && !multiMatchTxt.includes("命中"),
      "多档 matched_target 应显示顺位 2 · A100：" + multiMatchTxt);
    const matchHtml = run(C, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true,
      grab_progress:{active:true, next_check_at:${now + 30}, targets:[{accel:"L4"},{accel:"A100"}],
        tasks:[{id:"t-s",status:"submitting",try_count:1,targets:[{accel:"A100"}],matched_target:{accel:"A100",tier:1}},
               {id:"t-m",status:"submitting",try_count:1,targets:[{accel:"L4"},{accel:"A100"}],matched_target:{accel:"A100",tier:2}}]}}, ${now})`);
    ok(!matchHtml.includes("命中 #") && matchHtml.includes(">顺位 2 · A100<") && matchHtml.includes(">A100<"),
      "抢卡进度行应去掉命中前缀并区分单档与多档顺位文案");
    // 显式空交集 targets: [] 表示无匹配档位（已阻塞），绝不能回退为池默认
    const emptyIntGp = {active: true,
      next_check_at: now + 30, targets: [{accel: "L4"}, {accel: "A100"}],
      tasks: [{id: "t-blk", job_name: "blk-job", status: "waiting", try_count: 1, targets: []}],
    };
    const emptyIntHtml = run(C, `colabGrabProgressSec({pool_id:"colab:boss", provider_online:true, grab_progress:${JSON.stringify(emptyIntGp)}}, ${now})`);
    const emptyBadgeM = emptyIntHtml.match(/data-help="colab_grab_progress"[\s\S]*?<span class="badge b-mute tag-sm"([^>]*)>([^<]*)<\/span>/);
    ok(emptyBadgeM && emptyBadgeM[2] === "无匹配档位", "targets:[] 时顶栏灰胶囊应显示「无匹配档位」：" + (emptyBadgeM && emptyBadgeM[2]));
    ok(emptyBadgeM && emptyBadgeM[1].includes("不在当前池允许范围内") && !emptyBadgeM[1].includes("当前实际抢卡顺位"),
      "targets:[] 时顶栏 tooltip 应说明已阻塞而非声称当前实际抢卡顺位");
    has(emptyIntHtml, "无匹配档位", "主卡任务行 targets:[] 应显示「无匹配档位」");
    ok(!emptyIntHtml.includes(">L4 → A100<"), "主卡任务行 targets:[] 不得回退成池默认 L4 → A100");
    ok(run(C, `colabGrabNextInfo(${JSON.stringify(emptyIntGp)}, ${now}, {provider_online:true})`) === null,
      "仅含 targets:[] 阻塞任务时 colabGrabNextInfo 应跳过而不借池默认算出假倒计时");
    const emptyDrw = run(C, `(() => {
      const prev = CGRAB;
      CGRAB = {pid: "colab:boss", loading: false, busy: false, err: null, note: null, cfg: {targets: [{accel:"L4"}], interval_s: "30", default_wait_h: "0"},
        data: {is_owner: true, targets: [{accel:"L4"}, {accel:"A100"}], grab: {tasks: [{id: "t-blk", job_name: "blk-job", status: "waiting", try_count: 1, targets: []}], history: []}}};
      const h = colabGrabDrawer("colab:boss");
      CGRAB = prev;
      return h;
    })()`);
    has(emptyDrw, "无匹配档位", "抢卡抽屉任务行 targets:[] 应显示「无匹配档位」");
    ok(!emptyDrw.includes("L4 → A100 · 第 1 次尝试"), "抢卡抽屉任务行 targets:[] 不得回退成池默认顺位");
    const rNoWait = nextOf({
      targets: baseT, next_check_at: now + 300,
      tasks: [{id: "t-p", status: "paused", try_count: 1, next_retry_at: null}],
    }, {provider_online: true});
    ok(rNoWait === null, "无等待任务时必须忽略残留 next_check_at，不得产生假倒计时：" + JSON.stringify(rNoWait));
    const rOff = nextOf({
      targets: baseT, next_check_at: null,
      tasks: [{id: "t-new", status: "waiting", try_count: 0, next_retry_at: null}],
    }, {provider_online: false});
    ok(rOff?.kind === "offline" && rOff?.targetAt === null, "供给端离线且 next_check_at=null 不得显示假倒计时：" + JSON.stringify(rOff));
    const rCap = nextOf({
      targets: baseT, next_check_at: null,
      tasks: [{id: "t-cap", status: "waiting", try_count: 1, last_reason: "session_cap", next_retry_at: null}],
    }, {provider_online: true, detected_cap: 0, next_probe_at: now + 45});
    ok(rCap?.kind === "probe" && rCap?.targetAt === now + 45 && rCap?.label === "下次探测",
      "session_cap 且有 next_probe_at 时应对齐下次探测时刻：" + JSON.stringify(rCap));
    ok(run(C, `colabGrabReasonMeta("session_cap")?.note`) === "账号并发会话已满，已自动收敛上限",
      "session_cap 默认大白话原因应清晰");

    // 4. 编辑抽屉（池主）：仅保留安全并发上限输入（1–16），无双模式切换，精确提交 payload
    run(C, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hEditAuto = el(C, "drwp").innerHTML;
    clean(hEditAuto, "#1211 池主编辑抽屉自动探测并发上限");
    for (const key of ["min_balance_cu", "member_cu_limit"]) {
      has(hEditAuto, `data-cedf="${key}" value=""`);
      const validate = (v, prev) => run(C, `colabValidateEditForm({...CED,
        form:{...CED.form,${key}:"${v}"}, origForm:{...CED.origForm,${key}:"${prev}"}})`);
      ok(validate(-1, "").err && validate("Infinity", "").err, "拒绝非法 CU 限制");
      ok(validate(4.5, "").cfgPatch[key] === 4.5 && validate("", 4.5).cfgPatch[key] === null, "可设置和清空 CU 限制");
    }
    const deadlineRow = {eta_state:"estimated", est_start_ts:now+300, est_switch_ts:now, est_cu:8, available_cu:5,
      budget_ddl:true, lifetime_warning:"可能中途需换卡或超时"};
    const eta = row => run(C, `colabWaitingEtaCell(${JSON.stringify(row)}, ${now})`);
    for (const text of ["预计换卡", "预算不足", "可能中途需换卡或超时"]) {
      has(eta(deadlineRow), text);
      ok(!eta({...deadlineRow, other:true}).includes(text), "隐藏其他成员的预算和换卡详情");
    }
    for (const reason of ["触及低余额保护线", "成员 CU 上限已达"]) {
      has(eta({eta_state:"blocked", budget_block_reason:reason}), reason);
    }
    has(hEditAuto, 'data-colab-cap-edit="1"');
    ok(!hEditAuto.includes('data-ced="cap-mode"') && !hEditAuto.includes("手动封顶") && !hEditAuto.includes("切换模式保留原上限数字"),
      "编辑抽屉不得再展示并发模式开关或手动封顶文案");
    has(hEditAuto, "安全并发上限（1–16）", "编辑抽屉应展示安全并发上限标题");
    has(hEditAuto, 'data-cedf="max_concurrent" value="3"', "编辑抽屉必须回填 max_concurrent=3 而非 effective_cap=2");
    has(hEditAuto, 'data-colab-cap-probe="1"', "已有探测记录时应在编辑抽屉轻巧回显探测现状");
    // 修改安全并发上限为 6：展示清空探测记录提示并仅提交 max_concurrent
    run(C, 'CED.form.max_concurrent = "6"; render(false);');
    has(el(C, "drwp").innerHTML, "保存后会清空当前探测记录");
    calls.length = 0;
    await run(C, 'colabEditAct("save")');
    const capCall = calls.find(([u]) => u === "api/colab/pools/colab:boss/config");
    ok(capCall && JSON.stringify(capCall[1]) === JSON.stringify({max_concurrent: 6}),
      "修改安全并发上限应只提交 max_concurrent：" + JSON.stringify(capCall));

    ok(!hEditAuto.includes("<select"), "Colab 同卡并行策略不得使用原生 <select>");
    has(hEditAuto, 'class="seg form-seg colab-pack-seg" role="radiogroup" aria-label="同卡并行策略"');
    has(hEditAuto, 'role="radio" aria-checked="true" class="on" data-ced="pack_policy" data-v="pool">允许同池拼卡（默认）</button>');
    has(hEditAuto, '<span id="ced-pack-hint" class="sm mut">同池成员共享');
    has(hEditAuto, 'excl=gpu');
    has(hEditAuto, 'data-ced="pack_policy" data-v="off">单卡独占</button>');
    calls.length = 0;
    for (const [value, expectTxt] of [
      ["off", "每张卡一次只跑一个任务"],
      ["same_user", "仅同一用户的任务按资源余量共享容器"],
      ["pool", "同池成员共享容器"],
      ["same_user", "仅同一用户的任务按资源余量共享容器"],
    ]) {
      run(C, `colabEditAct("pack_policy", {v: "${value}"})`);
      const hAfter = el(C, "drwp").innerHTML;
      has(hAfter, `aria-checked="true" class="on" data-ced="pack_policy" data-v="${value}"`, `切换到 ${value} 后对应分段按钮应高亮`);
      has(hAfter, expectTxt, `切换到 ${value} 后应展示对应单行说明`);
    }
    await run(C, 'colabEditAct("save")');
    const policyCall = calls.find(([u]) => u === "api/colab/pools/colab:boss/config");
    ok(JSON.stringify(policyCall?.[1]) === JSON.stringify({pack_policy:"same_user"}), "单改拼卡策略只提交对应字段");
    const racks = run(C, `colabRacksSec({pool_id:"colab:boss", is_owner:true}, [{
      id:"vm", host:null, wc:{state:"busy", host_id:"vm", accel:"A100", draining:true, card_deadline:${now}+60, slots:[
        {project:"proj-a",job_name:"first",jobs_name:"a.txt",attempt_id:"slot-a",state:"running",used_vram_gb:2.5,progress:[4,7]},
        {project:"proj-b",job_name:"second",jobs_name:"b.txt",attempt_id:"slot-b",state:"start_pending",vram_gb:6},
        {state:"running",vram_gb:3}
      ]}}], ${now})`);
    clean(racks, "同卡多任务");
    has(racks, "临期排空 · 不再接单");
    for (const label of ["proj-a/first", "proj-b/second", "4/7", "2.5 GiB", "预留 6.0 GiB", "启动中", "其他成员任务"]) has(racks, label);
    ok((racks.match(/class="colab-slot"/g) || []).length === 3, "多槽应逐行展示");
    ok(!racks.includes('data-cp-act="release"'), "共享实例不显示整机释卡入口");
    ok((racks.match(/data-logtail="1"/g) || []).length === 2, "匿名行不提供日志");
    for (const aid of ["slot-a", "slot-b"]) has(racks, `data-lt-attempt="${aid}"`);

    // 5. 普通成员与非池主管理员权限边界：不显示编辑并发按钮/输入框，管理员代改权重绝不提交并发字段
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = [{...memSnap.colab_pools[0], is_owner: false, viewer_role: "member", actions: {}}];
    for (const x of [...memSnap.colab_pools[0].grab_progress.tasks, ...memSnap.colab_pools[0].warm_cards, ...memSnap.colab_pools[0].manual_sessions]) x.actions = {};
    const memMe = {...ctx.USER_ME, name: "amy", role: "user", admin: false, write: true, own: ["proj-a"], scopes: ["read", "project"]};
    const CM = mkCtx(ovSrc, memSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: memMe});
    CM.RR = RR;
    run(CM, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hMemDrw = el(CM, "drwp").innerHTML;
    clean(hMemDrw, "#1211 普通成员只读并发抽屉");
    has(hMemDrw, "低余额保护线（CU）");
    has(hMemDrw, "单成员 7 天限额（CU）");
    has(hMemDrw, "软上限：仅暂停新单，不强停在跑实验。");
    ok(!/data-cedf="(min_balance_cu|member_cu_limit|default_max_cu)"/.test(hMemDrw), "成员只读预算限制且无 default_max_cu 输入框");
    ok(!hMemDrw.includes('data-ced="clear-legacy-max-cu"'), "成员不可清除池主历史止损上限");
    ok(!hMemDrw.includes('data-ced="pack_policy"') && !hMemDrw.includes('data-cedf="pack_policy"'), "成员只能查看拼卡策略");
    has(hMemDrw, 'data-colab-cap-ro="1"', "普通成员应只读展示并发摘要");
    ok(!hMemDrw.includes('data-ced="cap-mode"') && !hMemDrw.includes('data-cedf="max_concurrent"'),
      "普通成员抽屉严禁渲染编辑并发模式按钮或并发上限输入框");

    calls.length = 0;
    const admMemberMe = {...ADMIN_ME, name: "amy", role: "admin", admin: true, write: true, scopes: ["read", "project", "admin"], own: ["proj-a"]};
    const CA = mkCtx(ovSrc, memSnap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: admMemberMe});
    CA.RR = RR;
    run(CA, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hAdmDrw = el(CA, "drwp").innerHTML;
    ok(!hAdmDrw.includes('data-ced="cap-mode"') && !hAdmDrw.includes('data-cedf="max_concurrent"'),
      "非池主管理员抽屉严禁渲染并发编辑控件");
    run(CA, 'CED.form.max_concurrent = "8"; CED.form.weights.bob = "1.5";');
    await run(CA, 'colabEditAct("save")');
    ok(!calls.some(([u]) => u === "api/colab/pools/colab:boss/config"),
      "非池主管理员不得向池主 config 提交任何修改：" + JSON.stringify(calls));
  });

  ta("overview", "#1214 Colab 供给健康四层鲁棒：6 级显示优先级、离线自动冻结无解冻按钮、结果抢救倒计时、result_held、guard_version 与普通成员隐私边界", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab_guard.json")));
    const now = snap.generated;
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(snap)};
      if (u === "api/colab/pools/colab:rescue/host") return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:rescue"])};
      if (u === "api/colab/pools/colab:memberoff/host") return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:memberoff"])};
      if (u === "api/colab/pools/colab:offrisk/cards/release") {
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:offrisk", session_name: "labmon-pool-boss-02", already_releasing: false, result_held: true})};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const bossMe = {...ADMIN_ME, name: "boss", own: ["proj-a", "proj-b"], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. colabSupplyMeta 6 级优先级顺序严格校验
    const meta = p => run(C, `colabSupplyMeta(${JSON.stringify(p)}, ${now})`);
    ok(meta({is_owner: true, provider_online: false, provider_frozen: true, lease_frozen: true, supply_alert: "rescuing", managed_unconfirmed: 2, rescue_count: 1, rescue_until: now + 900}).kind === "rescuing",
      "结果抢救必须高于释放未确认/离线/切主冻结");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: true, lease_frozen: true, supply_alert: "release_unconfirmed", managed_unconfirmed: 1}).kind === "release_unconfirmed",
      "释放未确认必须高于供给端离线与切主冻结");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: true, lease_frozen: true, supply_alert: "offline", managed_unconfirmed: 2}).kind === "offline_risk",
      "供给端离线且有托管卡必须高于切主冻结");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: true, lease_frozen: true, supply_alert: "offline", managed_unconfirmed: 0}).kind === "lease_frozen",
      "无托管卡时切主冻结优先于离线无卡提示");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: false, provider_status: "reconciling", supply_alert: "reconciling"}).kind === "reconciling",
      "恢复核对中应识别为 reconciling");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: false, provider_status: "stale", provider_info: {configured: true, last_seen: now - 150}}).kind === "stale",
      "已配置供给端超时应识别为短时异常 stale");
    ok(meta({is_owner: true, provider_online: false, provider_frozen: false, provider_status: "stale", provider_info: {configured: false, last_seen: null}}).kind === "unconfigured",
      "从未配置供给端的新池不得误判为短时异常");
    const firstFailure = {is_owner: true, provider_status: "online", provider_online: false, supply_alert: null,
      provider_info: {online: true, reconciled: false, sessions_error: "网络瞬态抖动"}};
    const firstMeta = meta(firstFailure);
    ok(firstMeta.blocked && !firstMeta.showBanner && firstMeta.label === "本机供给端在线", "首轮瞬断仍阻断派单，保持在线徽标");
    const probing = {...firstFailure, provider_status: "reconciling", supply_alert: "reconciling"};
    ok(meta(probing).label === "正在确认运行状态" && meta(probing).showBanner, "连续失败同时显示确认徽标和横幅");
    ok(meta(probing).sessionHint.includes("连接抖动"), "连续失败展示归一化脱敏短因");
    const checking = {...probing, provider_info: {online: true, reconciled: false}};
    ok(meta(checking).title === "正在确认运行实例", "持续在线时使用中性核对标题");
    const held = meta({...checking, supply_alert: "rescuing", rescue_count: 1});
    ok(held.extra.includes("正在确认运行实例") && !held.extra.includes("重连"), "抢救横幅的附加说明与核对标题一致");
    const ambiguous = {sessions_ambiguous: true, unnamed_session_count: 2};
    const banner = info => run(C, `colabSupplyBanner(${JSON.stringify({...probing, provider_info: info})}, ${now})`);
    has(banner(ambiguous), "未命名会话（?）");
    has(banner({sessions_ambiguous: true}), "身份冲突");
    has(banner({...ambiguous, sessions_error: "连接超时"}), "会话列表查询失败：连接超时");
    const quiet = meta({...firstFailure, provider_online: true, provider_info: {unnamed_session_count: 2}});
    ok(!quiet.showBanner && quiet.sessionHint.includes("已跳过 2 个未命名个人会话"), "在线时只显示次要提示");
    ok(!meta({...probing, is_owner: false, provider_info: ambiguous}).sessionHint, "成员不可见个人会话诊断");
    const mOldProv = meta({is_owner: true, provider_online: true, provider_status: "online", provider_info: {online: true, reconciled: true, guard_version: 0}});
    ok(mOldProv.kind === "ok" && mOldProv.upgradeHint.includes("版本较旧"), "旧版供给端 guard_version=0 应提示升级：" + JSON.stringify(mOldProv));

    // 2. 合成快照整页渲染：结果抢救、离线有卡告警、恢复核对中、普通成员只见暂停不泄池主敏感字段
    const hRescue = page(C, "#/colab");
    clean(hRescue, "#1214 overview_colab_guard #/colab (rescue)");
    // PR #1388 R1 回归：未选中的故障池（离线 + supply_alert="rescuing"/offline_risk + 有托管卡 + grab_attention=null）在切换条中必标红且显故障短词，绝不误显绿点
    const rescuePill = hRescue.match(/<a [^>]*data-ent-id="colab:rescue"[^>]*>[\s\S]*?<\/a>/)?.[0] || "";
    const offPill = hRescue.match(/<a [^>]*data-ent-id="colab:offrisk"[^>]*>[\s\S]*?<\/a>/)?.[0] || "";
    const recPill = hRescue.match(/<a [^>]*data-ent-id="colab:reconcile"[^>]*>[\s\S]*?<\/a>/)?.[0] || "";
    has(rescuePill, "ent-sw-dot-bad", "结果抢救池切换条胶囊必标红：" + rescuePill);
    has(rescuePill, "结果抢救中", "结果抢救池切换条应显故障短词：" + rescuePill);
    ok(!rescuePill.includes("ent-sw-dot-ok"), "结果抢救池绝不可显示绿点");
    has(offPill, "ent-sw-dot-bad", "离线有卡计费风险池（即使未选中且 grab_attention=null）必标红：" + offPill);
    has(offPill, "离线 · 计费风险", "离线有卡池切换条应显计费风险短词：" + offPill);
    ok(!offPill.includes("ent-sw-dot-ok"), "离线有卡池绝不可误显绿点");
    has(recPill, "ent-sw-dot-warn", "恢复确认池切换条必标黄：" + recPill);
    has(recPill, "确认中", "恢复确认池切换条应显确认中短词：" + recPill);
    const hOff = page(C, "#/colab/mine/colab%3Aoffrisk");
    clean(hOff, "#1214 overview_colab_guard #/colab/mine/colab:offrisk");
    const hRec = page(C, "#/colab/mine/colab%3Areconcile");
    clean(hRec, "#1214 overview_colab_guard #/colab/mine/colab:reconcile");
    const hMemPage = page(C, "#/colab/shared");
    clean(hMemPage, "#1214 overview_colab_guard #/colab/shared");
    has(hRescue, 'data-colab-supply="colab:rescue" data-supply-kind="rescuing"', "结果抢救池应渲染高优抢救横幅");
    has(hRescue, "实验结果尚未同步");
    has(hRescue, 'data-cgrab-lbl="剩余抢救"', "结果抢救横幅与热卡应接入统一倒计时");
    has(hRescue, "Drive 短期授权已过期");
    has(hOff, 'data-colab-supply="colab:offrisk" data-supply-kind="offline_risk"', "离线有卡池应渲染计费风险横幅");
    has(hOff, "仍有 2 张托管卡可能计费，已暂停新派单");
    has(hRec, 'data-colab-supply="colab:reconcile" data-supply-kind="reconciling"', "恢复确认池应渲染正在确认横幅");
    has(hRec, "正在确认运行实例");
    ok(!hRec.includes("已重连"), "在线核对不能推断供给端刚重连");
    has(hMemPage, 'data-colab-supply="colab:memberoff" data-supply-kind="offline_frozen"', "普通成员视角离线池应渲染温和离线提示");
    has(hMemPage, "新任务暂停派发，当前排队记录已保留");
    // 自动恢复型 provider_frozen 严禁展示人工解冻按钮，且禁用立即试抢和收编
    ok(!(hRescue + hOff + hRec).includes('data-cp-act="grab-unfreeze"'), "自动恢复型供给冻结绝不可展示人工解冻按钮");
    const offCardHtml = hOff.slice(hOff.indexOf('data-colab-pool="colab:offrisk"'));
    const tryBtnOff = offCardHtml.match(/<button[^>]*data-cp-act="grab-try"[^>]*>/);
    ok(!!tryBtnOff && tryBtnOff[0].includes(" disabled") && tryBtnOff[0].includes("自动冻结"), "供给端冻结时主卡立即试抢必须禁用：" + (tryBtnOff ? tryBtnOff[0] : "缺失"));
    const adoptBtnOff = offCardHtml.match(/<button[^>]*data-cp-act="adopt"[^>]*>/);
    ok(!!adoptBtnOff && adoptBtnOff[0].includes(" disabled"), "供给端冻结时收编按钮必须禁用");
    // 普通成员区块严禁泄露任何池主敏感风险文案
    const memCardHtml = hMemPage.slice(hMemPage.indexOf('data-colab-pool="colab:memberoff"'));
    ok(!memCardHtml.includes("可能计费") && !memCardHtml.includes("结果抢救") && !memCardHtml.includes("离线保护已启用") && !memCardHtml.includes("旧实例无离线兜底"),
      "普通成员卡片严禁泄露池主计费风险、抢救详情或看门狗版本");

    // 3. guard_version 严格门禁：未知/null/缺失绝不虚报「离线保护已启用」
    const rescueCardHtml = hRescue.slice(hRescue.indexOf('data-colab-pool="colab:rescue"'));
    const protCount = (rescueCardHtml.match(/离线保护已启用/g) || []).length;
    ok(protCount === 1, `仅 guard_version>=1 的 1 张实例可显示离线保护已启用，实得 ${protCount}`);
    has(rescueCardHtml, "旧实例无离线兜底", "显式 guard_version=null 的旧实例应提示无离线兜底而非已保护");

    // 4. colabNavAlerts：池主每池每个有效供给故障只计一次，切主冻结不与 grab_attention.frozen 重复，普通成员不加红点
    const navCnt = run(C, `(() => {
      const orig = D.colab_pools;
      try {
        D.colab_pools = [
          {pool_id: "colab:p1", owner: "boss", label: "P1", members: ["boss"], shared: false, is_owner: true, provider_online: false, provider_frozen: true, supply_alert: "rescuing", managed_unconfirmed: 2, rescue_count: 2, rescue_until: ${now + 600}, grab_attention: null},
          {pool_id: "colab:p2", owner: "boss", label: "P2", members: ["boss"], shared: false, is_owner: true, provider_online: true, provider_frozen: false, lease_frozen: true, grab_attention: {frozen: true, count: 1, paused_only: false}},
          {pool_id: "colab:p3", owner: "carol", label: "P3", members: ["carol", "boss"], shared: true, is_owner: false, provider_online: false, provider_frozen: true, supply_alert: "offline", managed_unconfirmed: 3, grab_attention: null},
        ];
        return colabNavAlerts();
      } finally { D.colab_pools = orig; }
    })()`);
    ok(navCnt === 2, `P1 供给抢救计 1 次 + P2 切主冻结不重复计 1 次 + P3 普通成员 0 次 = 2，实际 ${navCnt}`);

    // 5. colabGrabNextInfo / colabGrabDrawer / 抢救倒计时归零文案 / 双重冻结
    const rProvFrozen = run(C, `colabGrabNextInfo({targets: [{accel: "A100"}], next_check_at: ${now + 120}, tasks: [{id: "t1", status: "waiting"}]}, ${now}, {provider_online: false, provider_frozen: true, provider_status: "offline"})`);
    ok(rProvFrozen?.kind === "provider_frozen" && rProvFrozen?.targetAt === null, "供给冻结时不得显示虚假倒计时：" + JSON.stringify(rProvFrozen));
    const rDualFrozen = run(C, `colabGrabNextInfo({lease_frozen: true, targets: [{accel: "A100"}], tasks: [{id: "t1", status: "waiting"}]}, ${now}, {provider_online: false, provider_frozen: true, lease_frozen: true})`);
    ok(rDualFrozen?.kind === "frozen" && rDualFrozen?.text.includes("供给端离线"), "双重冻结应同时说明切主与供给离线：" + JSON.stringify(rDualFrozen));
    ok(run(C, `colabGrabCountdownText("剩余抢救", ${now - 1}, ${now})`) === "抢救窗已到期，等待最终确认", "抢救倒计时归零文案应清晰");

    // 打开抢卡抽屉：显示结果抢救横幅、禁用立即试抢且无人工解冻按钮；普通成员抽屉绝不补齐池主风险字段
    run(C, 'nav("#/colab/grab/colab%3Arescue")');
    await new Promise(r => setTimeout(r, 15));
    const hDrwRescue = el(C, "drwp").innerHTML;
    clean(hDrwRescue, "#1214 抢卡抽屉结果抢救");
    has(hDrwRescue, 'data-colab-supply="colab:rescue" data-supply-kind="rescuing"');
    ok(!hDrwRescue.includes('data-cgrab="unfreeze"'), "非切主冻结的抢卡抽屉不得展示人工解冻按钮");
    const drwTry = hDrwRescue.match(/<button[^>]*data-cgrab="try_now"[^>]*>/);
    ok(!!drwTry && drwTry[0].includes(" disabled"), "抢卡抽屉供给冻结时立即试抢必须禁用");

    run(C, 'nav("#/colab/grab/colab%3Amemberoff")');
    await new Promise(r => setTimeout(r, 15));
    const hDrwMem = el(C, "drwp").innerHTML;
    has(hDrwMem, "允许机型");
    ok(!/data-cgrabf=|data-cgrab="(?:gpu-|save-cfg)|data-cgrab-sort/.test(hDrwMem), "成员不可编辑或拖拽抢卡配置");
    clean(hDrwMem, "#1214 普通成员抢卡抽屉");
    has(hDrwMem, 'data-colab-supply="colab:memberoff" data-supply-kind="offline_frozen"');
    ok(!hDrwMem.includes("可能计费") && !hDrwMem.includes("结果抢救"), "普通成员抢卡抽屉不得泄露池主风险字段");

    // 6. colabWarmReleaseSpec 与 result_held：结果未确认时提前预警，返回 result_held=true 绝不报已停止
    const specRisk = run(C, 'colabWarmReleaseSpec({pool_id: "colab:offrisk", actions: {}}, {actions:{release:{allowed:true,confirm:true,result_risk:true}},state: "warm_idle", session_name: "labmon-pool-boss-02", result_state: "pending"}, "colab-l4-idle", "L4")');
    ok(specRisk && specRisk.menuItem.sub.includes("结果未确认") && specRisk.subPop.body().includes("结果抢救"),
      "存在未确认结果时 colabWarmReleaseSpec 必须提示将转入抢救：" + JSON.stringify(specRisk));
    run(C, 'popToggle("colab", JSON.stringify(["release-warm", "colab:offrisk", "labmon-pool-boss-02"]), {route: location.hash});');
    await run(C, 'colabPoolAct("release-warm", {cpid: "colab:offrisk", sname: "labmon-pool-boss-02", hid: "colab-l4-idle", cpYes: "1"})');
    ok(run(C, "CMSG").includes("转入结果抢救保护，暂未停止实例"), "后端返回 result_held=true 时必须明确提示暂未停止实例：" + run(C, "CMSG"));

    // 7. 权限变化防缓存串用：从池主降级为成员时 colabPruneAccess 清理旧抢卡抽屉缓存
    run(C, 'nav("#/colab/grab/colab%3Arescue")');
    await new Promise(r => setTimeout(r, 15));
    ok(run(C, 'Boolean(CGRAB && CGRAB.data && CGRAB.data.is_owner === true)'), "池主打开抢卡抽屉应有 is_owner=true 缓存");
    run(C, 'D.colab_pools[0].is_owner = false; colabPruneAccess();');
    ok(run(C, "CGRAB === null"), "权限角色变化后 colabPruneAccess 必须立即清空旧 CGRAB 缓存防敏感字段串用");
  });

  ta("overview", "#2227 PR-1：冻结优先于核对失败/确认中、持续核对失败满 180s 转 reconcile_failed、空池历史非零速率过期风险仅池主可见", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab_supply.json")));
    const now = snap.generated;
    const bossMe = {...ADMIN_ME, name: "boss", own: ["proj-a"], scopes: ["read", "project", "admin"]};
    const fakeFetch = async url => {
      const m = String(url).match(/\/api\/colab\/pools\/([^/]+)\/host/);
      if (m) {
        const pid = decodeURIComponent(m[1]);
        const hv = snap._colab_host?.[pid];
        if (hv) return {ok: true, status: 200, json: async () => hv, text: async () => JSON.stringify(hv)};
      }
      return {ok: true, status: 200, json: async () => ({ok: true}), text: async () => "{}"};
    };
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. colabSupplyMeta 冻结优先与 reconcile_failed 语义
    const meta = p => run(C, `colabSupplyMeta(${JSON.stringify(p)}, ${now})`);
    const latched = meta({is_owner: true, provider_online: false, provider_frozen: true, provider_status: "reconciling", supply_alert: "reconciling", managed_unconfirmed: 0});
    ok(latched.kind === "offline_frozen" && latched.providerStatus === "offline" && latched.blocked, "provider_frozen=true 必须优先于 reconciling：" + JSON.stringify(latched));
    const latchedFail = meta({is_owner: true, provider_online: false, provider_frozen: true, provider_status: "reconcile_failed", supply_alert: "reconcile_failed", managed_unconfirmed: 0});
    ok(latchedFail.kind === "offline_frozen" && latchedFail.providerStatus === "offline", "provider_frozen=true 必须优先于 reconcile_failed：" + JSON.stringify(latchedFail));
    const recFailOwner = meta({is_owner: true, provider_online: false, provider_frozen: false, provider_status: "reconcile_failed", supply_alert: "reconcile_failed", provider_info: {online: true, reconciled: false, unreconciled_since: now - 195, sessions_error: "连接超时"}});
    ok(recFailOwner.kind === "reconcile_failed" && recFailOwner.level === "warn" && !recFailOwner.attention && recFailOwner.blocked && recFailOwner.showBanner, "池主持续核对失败应出 warn 横幅且不计红点：" + JSON.stringify(recFailOwner));
    ok(recFailOwner.extra.includes("连接超时") && recFailOwner.extra.includes("已持续"), "池主核对失败应展示短因与持续时长：" + JSON.stringify(recFailOwner));
    const recFailMem = meta({is_owner: false, provider_online: false, provider_frozen: false, provider_status: "reconcile_failed", provider_info: {online: true, reconciled: false, unreconciled_since: now - 195, sessions_error: "连接超时"}});
    ok(recFailMem.kind === "reconcile_failed" && !recFailMem.sessionHint && !recFailMem.extra, "成员不得看到会话错误或持续起点诊断：" + JSON.stringify(recFailMem));

    // 2. colabGrabNextInfo 覆盖 reconcile_failed 与冻结优先
    const rFail = run(C, `colabGrabNextInfo({targets: [{accel: "L4"}], next_check_at: ${now + 60}, tasks: [{id: "t1", status: "waiting"}]}, ${now}, {provider_online: false, provider_frozen: false, provider_status: "reconcile_failed"})`);
    ok(rFail?.kind === "reconcile_failed" && rFail?.targetAt === null && rFail?.label === "核对失败", "抢卡进度应展示核对失败且无假倒计时：" + JSON.stringify(rFail));
    const rFrozOverFail = run(C, `colabGrabNextInfo({targets: [{accel: "L4"}], tasks: [{id: "t1", status: "waiting"}]}, ${now}, {provider_online: false, provider_frozen: true, provider_status: "reconcile_failed"})`);
    ok(rFrozOverFail?.kind === "provider_frozen", "抢卡进度冻结应优先于核对失败：" + JSON.stringify(rFrozOverFail));

    // 3. 合成快照整页渲染：切换条、主卡与抢卡抽屉一致
    const hLatched = page(C, "#/colab/mine/colab%3Alatched");
    clean(hLatched, "#2227 overview_colab_supply #/colab/mine/colab:latched");
    has(hLatched, 'data-colab-supply="colab:latched" data-supply-kind="offline_frozen"', "重连仍冻结池主卡应显示离线冻结而非确认中");
    const uncheckedPill = hLatched.match(/<a [^>]*data-ent-id="colab:unchecked"[^>]*>[\s\S]*?<\/a>/)?.[0] || "";
    has(uncheckedPill, "ent-sw-dot-warn", "核对失败池切换条应标黄");
    has(uncheckedPill, "核对失败", "核对失败池切换条应显示核对失败");
    const hUnchecked = page(C, "#/colab/mine/colab%3Aunchecked");
    clean(hUnchecked, "#2227 overview_colab_supply #/colab/mine/colab:unchecked");
    has(hUnchecked, 'data-colab-supply="colab:unchecked" data-supply-kind="reconcile_failed"', "长期核对失败池主卡应显示 reconcile_failed");
    has(hUnchecked, "会话核对失败，已暂停派单");
    has(hUnchecked, "通信仍在线");
    const hHistory = page(C, "#/colab/mine/colab%3Ahistory");
    clean(hHistory, "#2227 overview_colab_supply #/colab/mine/colab:history");
    has(hHistory, 'data-colab-stale-risk="colab:history"', "空池历史非零速率过期风险应渲染池主提示条");
    has(hHistory, "1 个活跃实例");
    has(hHistory, "13.1 CU/h");
    has(hHistory, "Colab 网页");
    ok(!hHistory.includes("仍在扣费"), "历史过期速率不得声称当前仍在扣费");
    ok(snap._colab_supply["colab:history"].alerted === false, "空池历史非零速率不触发手机推送去重位");

    // 4. 普通成员视角严禁出现历史非零速率过期风险提示（按后端权限契约剥离过期字段；另验证即便脏数据带字段 banner 也拒绝渲染）
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = memSnap.colab_pools.map(p => p.pool_id === "colab:history"
      ? {...p, is_owner: false, owner: "boss", members: ["boss", "amy"], shared: true, role: "member"}
      : p);
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const CMem = mkCtx(ovSrc, memSnap, {hash: "#/colab/shared/colab%3Ahistory", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CMem.RR = RR;
    const hMemHist = page(CMem, "#/colab/shared/colab%3Ahistory");
    clean(hMemHist, "#2227 overview_colab_supply member history");
    ok(!hMemHist.includes('data-colab-stale-risk="colab:history"'), "即使脏数据保留历史字段，成员视角也绝不得渲染池主过期风险横幅");
    const memCleanSnap = JSON.parse(JSON.stringify(memSnap));
    memCleanSnap.colab_pools = memCleanSnap.colab_pools.map(p => p.pool_id === "colab:history"
      ? {...p, rate: null, active: null, updated: null, sync_stale: null}
      : p);
    const CMemClean = mkCtx(ovSrc, memCleanSnap, {hash: "#/colab/shared/colab%3Ahistory", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CMemClean.RR = RR;
    const hMemClean = page(CMemClean, "#/colab/shared/colab%3Ahistory");
    ok(!hMemClean.includes('data-colab-stale-risk="colab:history"') && !hMemClean.includes("13.1"), "成员视角不得展示池主历史非零速率过期提示");

    // 5. 抢卡抽屉同步显示 reconcile_failed
    run(C, 'nav("#/colab/grab/colab%3Aunchecked")');
    await new Promise(r => setTimeout(r, 15));
    const hDrwUnchecked = el(C, "drwp").innerHTML;
    clean(hDrwUnchecked, "#2227 抢卡抽屉核对失败");
    has(hDrwUnchecked, 'data-colab-supply="colab:unchecked" data-supply-kind="reconcile_failed"');
    ok(!hDrwUnchecked.includes('data-cgrab="unfreeze"'), "核对失败抢卡抽屉不得展示人工解冻按钮");
  });

  ta("overview", "#2227 PR-2：Colab 统计健康横幅区分登录过期、代理异常、连续失败与过期，且仅池主可见", async () => {
    const snap = structuredClone(J("overview_colab_supply.json"));
    const now = snap.generated;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const fakeFetch = async u => {
      const mHost = String(u).match(/^api\/colab\/pools\/([^/]+)\/host$/);
      if (mHost) return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host[decodeURIComponent(mHost[1])])};
      return {ok: true, status: 200, json: async () => ({ok: true}), text: async () => "{}"};
    };
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;

    // 1. colabStatsHealthMeta 纯判定：ok/retrying/null 静默，auth/proxy/failed/stale 分级清晰，且覆盖顶层显式 null
    const sm = (p, opts = {}) => run(C, `colabStatsHealthMeta(${JSON.stringify(p)}, ${JSON.stringify(opts)})`);
    ok(sm({is_owner: true, stats_health: null, provider_info: {stats_health: {status: "auth", issue: "usage"}}}) === null, "顶层显式 stats_health:null 不得回退读旧嵌套字段");
    ok(sm({is_owner: true, stats_health: {status: "ok", issue: null}}) === null, "ok 不出横幅");
    ok(sm({is_owner: true, stats_health: {status: "retrying", issue: null}}) === null, "retrying 不出横幅");
    const driveAuth = sm({is_owner: true, stats_health: {status: "auth", issue: "drive", usage: {status: "ok"}, drive: {status: "auth", fail_streak: 2, last_success_at: null}}});
    ok(driveAuth && driveAuth.title.includes("Drive") && driveAuth.message.includes("labmon colab drive-login") && driveAuth.extra.includes("CU 统计正常") && driveAuth.extra.includes("尚无成功记录"), "Drive 登录过期文案与单通道正常提示异常：" + JSON.stringify(driveAuth));
    const failedCu = sm({is_owner: true, stats_health: {status: "failed", issue: "usage", usage: {status: "failed", fail_streak: 4, last_success_at: now - 400}, drive: {status: "ok"}}});
    ok(failedCu && failedCu.badge === "连续失败" && failedCu.extra.includes("4 次") && failedCu.extra.includes("Drive 统计正常"), "CU 连续失败提示异常：" + JSON.stringify(failedCu));
    ok(sm({is_owner: true, stats_health: {status: "stale", issue: "usage"}}, {hasStaleRisk: true}) === null, "已有历史非零速率过期横幅时不重复渲染第二条 CU stale 横幅");

    // 2. 合成快照整页渲染：provider_status 仍为 online，不触发离线提醒与侧栏红点
    const hAuth = page(C, "#/colab/mine/colab%3Astats_auth");
    clean(hAuth, "#2227 overview_colab_supply #/colab/mine/colab:stats_auth");
    has(hAuth, 'data-colab-stats-health="colab:stats_auth" data-stats-status="auth" data-stats-issue="usage"');
    has(hAuth, "colab usage");
    has(hAuth, "Drive 统计正常");
    ok(!hAuth.includes('data-colab-supply="colab:stats_auth"'), "登录过期不得伪装成供给端离线横幅");
    const hProxy = page(C, "#/colab/mine/colab%3Astats_proxy");
    clean(hProxy, "#2227 overview_colab_supply #/colab/mine/colab:stats_proxy");
    has(hProxy, 'data-colab-stats-health="colab:stats_proxy" data-stats-status="proxy" data-stats-issue="usage"');
    has(hProxy, "本机代理不可达或网络波动");
    has(hProxy, "已连续失败 3 次");
    ok(!hProxy.includes('data-colab-supply="colab:stats_proxy"'), "代理异常不得伪装成供给端离线横幅");
    ok(snap._colab_supply["colab:stats_auth"].alerted === false && snap._colab_supply["colab:stats_proxy"].alerted === false, "统计异常不触发手机推送");

    // 3. 设置抽屉同步渲染统计健康横幅
    run(C, 'nav("#/colab/edit/colab%3Astats_auth")');
    await new Promise(r => setTimeout(r, 15));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#2227 设置抽屉统计健康");
    has(hEdit, 'data-colab-stats-health="colab:stats_auth" data-stats-status="auth" data-stats-issue="usage"');

    // 4. 成员视角零泄露（即使脏数据保留 stats_health 也不得渲染）
    const memSnap = JSON.parse(JSON.stringify(snap));
    memSnap.colab_pools = memSnap.colab_pools.map(p => p.pool_id === "colab:stats_auth"
      ? {...p, is_owner: false, owner: "boss", members: ["boss", "amy"], shared: true, role: "member"}
      : p);
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const CMem = mkCtx(ovSrc, memSnap, {hash: "#/colab/shared/colab%3Astats_auth", filename: "overview.js", fetch: fakeFetch, me: amyMe});
    CMem.RR = RR;
    const hMem = page(CMem, "#/colab/shared/colab%3Astats_auth");
    clean(hMem, "#2227 overview_colab_supply member stats_auth");
    ok(!hMem.includes("data-colab-stats-health") && !hMem.includes("colab usage"), "普通成员不得看到池主统计健康横幅或重登指令");

    // 5. 英文渲染
    const CEn = mkCtx(ovSrc, snap, {hash: "#/colab/mine/colab%3Astats_proxy", filename: "overview.js", fetch: fakeFetch, me: {...bossMe, lang: "en", resolved_lang: "en"}});
    CEn.RR = RR;
    const hEn = page(CEn, "#/colab/mine/colab%3Astats_proxy");
    has(hEn, "Local proxy unreachable or network unstable");
    has(hEn, "3 failure(s) in a row");
  });

  ta("overview", "#2183 Colab 成员撤权取消重接展示与确认释卡透传回归", async () => {
    const snap = structuredClone(J("overview_colab.json"));
    const calls = [];
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const p = snap.colab_pools[0];
    p.warm_cards = [
      {
        session_name: "labmon-pool-boss-c1", host_id: "colab-c1", instance_id: "inst-c1", accel: "L4",
        state: "reconcile_hold",
        recovery: {phase: "cancel_pending", generation: 2, blocked_by: "result_unconfirmed", blocked_reason: "结果交付未确认，继续保卡"},
        actions: {release: {allowed: false, visible: true, confirm: true, reason: "结果交付未确认，继续保卡", confirm_recovery_cancel: true, recovery_generation: 2}},
      },
      {
        session_name: "labmon-pool-boss-c2", host_id: "colab-c2", instance_id: "inst-c2", accel: "L4",
        state: "reconcile_hold",
        recovery: {phase: "cancel_verified", generation: 5, blocked_by: null, blocked_reason: null},
        actions: {release: {allowed: true, visible: true, confirm: true, reason: null, confirm_recovery_cancel: true, recovery_generation: 5}},
      },
    ];
    const C = mkCtx(ovSrc, snap, {
      hash: "#/colab", filename: "overview.js", me: bossMe,
      fetch: async (u, o) => {
        const body = o?.body ? JSON.parse(o.body) : null;
        calls.push([u, body]);
        if (u.endsWith("/cards/release")) return {ok: true, status: 200, json: async () => ({ok: true, session_name: body.session_name})};
        if (u === "overview.json" || u.startsWith("overview.json?")) return {ok: true, status: 200, json: async () => structuredClone(snap)};
        return {ok: true, status: 200, json: async () => ({ok: true})};
      },
    });
    const html = run(C, "colabPage()");
    has(html, "取消重接", "取消恢复卡应显示取消重接徽标");
    has(html, "正在取消保卡重接，仍在计费", "cancel_pending 卡应提示持续计费");
    has(html, "结果交付未确认，继续保卡", "cancel_pending 卡应展示阻塞原因");
    has(html, "原实例已核实，可确认释卡", "cancel_verified 卡应展示已核实可释卡提示");
    const spec = run(C, 'colabWarmReleaseSpec(D.colab_pools[0], D.colab_pools[0].warm_cards[1], "colab-c2", "L4")');
    ok(spec && spec.menuItem.label.includes("确认取消重接并释卡") && spec.menuItem.attrs.includes('data-rec-gen="5"'),
      "cancel_verified 卡应生成专属确认规格与代次属性");
    run(C, 'popToggle("colab", JSON.stringify(["release-warm", "colab:boss", "labmon-pool-boss-c2"]), {route: location.hash});');
    await run(C, 'colabPoolAct("release-warm", {cpid: "colab:boss", sname: "labmon-pool-boss-c2", hid: "colab-c2", iid: "inst-c2", recCancel: "1", recGen: "5", cpYes: "1"})');
    const relCall = calls.find(([u]) => u.endsWith("/cards/release"));
    ok(relCall && relCall[1].confirm_recovery_cancel === true && relCall[1].recovery_generation === 5 && relCall[1].instance_id === "inst-c2",
      "取消恢复确认释卡必须原样透传 confirm_recovery_cancel/recovery_generation/instance_id：" + JSON.stringify(relCall));
  });

  ta("overview", "#2002 Colab 热卡保留外提主区、默认 3600s、预设/自定义换算、0 值警示与中英文回归", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    const calls = [];
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const memMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const mkFetch = (poolRef) => async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/colab/pools/colab:boss/host") return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:boss"])};
      if (u === "api/colab/pools/colab:boss/config" && body) {
        if (typeof body.idle_release_s === "number") poolRef.idle_release_s = body.idle_release_s;
        return {ok: true, status: 200, json: async () => ({ok: true, pool: structuredClone(poolRef)})};
      }
      if (u === "api/me") return {ok: true, status: 200, json: async () => structuredClone(bossMe)};
      if (u === "overview.json" || u.startsWith("overview.json?")) return {ok: true, status: 200, json: async () => structuredClone(snapDef)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };

    // 1. 新池默认 3600s，高亮「1 小时」，无 <select>，主区紧跟并发上限，高级策略不含旧输入框/摘要
    const snapDef = structuredClone(snap);
    snapDef.colab_pools[0].idle_release_s = 3600;
    const C = mkCtx(ovSrc, snapDef, {hash: "#/colab/edit/colab%3Aboss", filename: "overview.js", fetch: mkFetch(snapDef.colab_pools[0]), me: bossMe});
    C.RR = RR;
    ok(run(C, "COLAB_POOL_DEFAULTS.idle_release_s") === 3600, "前端默认 idle_release_s 必须为 3600");
    run(C, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hDef = el(C, "drwp").innerHTML;
    clean(hDef, "#2002 热卡保留默认态（中文）");
    const keepStart = hDef.indexOf('data-colab-keep-edit="1"');
    const advStart = hDef.indexOf('data-cedfold="adv"');
    ok(keepStart > hDef.indexOf('data-colab-cap-edit="1"') && keepStart < hDef.indexOf('data-cedfold="cu_guard"') && hDef.indexOf('data-cedfold="cu_guard"') < advStart,
      "「热卡保留」必须紧跟并发上限位于主区");
    const keepSeg = hDef.slice(keepStart, hDef.indexOf('data-cedfold="cu_guard"'));
    ok(!keepSeg.includes("<select"), "「热卡保留」不得使用原生 <select>");
    for (const lbl of ["热卡保留", "10 分", "1 小时", "6 小时", "24 小时", "自定义", "从热卡确认空闲开始计时，修改后下次同步生效。临期排空与任务异常不提前释卡；手动释卡、物理寿命到期，或全部控制链路失联满 1 小时且符合止损条件时仍可能停卡。"]) {
      has(keepSeg, lbl);
    }
    has(keepSeg, 'class="on" data-ced="idle_preset" data-v="3600"');
    ok(!keepSeg.includes('data-colab-keep-custom="1"') && !keepSeg.includes('data-colab-keep-zero="1"'), "命中预设时默认收起自定义区且无 0 值警示");
    const advOnly = hDef.slice(advStart);
    ok(!advOnly.includes('data-cedf="idle_release_s"') && !advOnly.includes("热卡空闲释卡") && advOnly.includes("超时 360m"), "高级策略必须移除旧输入框与重复空闲摘要");

    // 2. 切换预设 -> 自定义分钟/小时换算 -> 0 值警告 -> 越界校验 -> 保存提交秒数
    await run(C, 'colabEditAct("idle_preset", {v: "21600"})');
    ok(run(C, "CED.form.idle_release_s") === "21600", "点「6 小时」应更新 idle_release_s=21600");
    has(el(C, "drwp").innerHTML, 'class="on" data-ced="idle_preset" data-v="21600"');
    await run(C, 'colabEditAct("idle_preset", {v: "custom"})');
    const hCus = el(C, "drwp").innerHTML;
    clean(hCus, "#2002 热卡保留自定义展开");
    has(hCus, 'data-colab-keep-custom="1"');
    has(hCus, 'data-ced="idle_unit" data-v="m"');
    has(hCus, 'data-ced="idle_unit" data-v="h"');
    await run(C, 'colabEditAct("idle_unit", {v: "m"})');
    run(C, 'colabEditInput({type: "number", dataset: {cedf: "idle_custom"}, value: "15"})');
    ok(run(C, "CED.form.idle_release_s") === "900", "自定义 15 分钟应换算为 900 秒");
    await run(C, 'colabEditAct("idle_unit", {v: "h"})');
    ok(run(C, "CED.form.idle_release_s") === "900" && run(C, "CED.idleCustomVal") === "0.25", "切至小时应保持 900 秒并回显 0.25");
    run(C, 'colabEditInput({type: "number", dataset: {cedf: "idle_custom"}, value: "0"})');
    ok(run(C, "CED.form.idle_release_s") === "0", "输入 0 应换算为 0 秒");
    has(run(C, 'colabEditKeepSec(CED, true, "")'), 'data-colab-keep-zero="1"', "设为 0 必须显示风险提示");
    run(C, 'colabEditInput({type: "number", dataset: {cedf: "idle_custom"}, value: "25"})');
    ok(run(C, "colabValidateEditForm(CED).err") === "热卡保留时长须在 0–24 小时（0–86400 秒）之间", "超 24 小时必须拦截校验");
    run(C, 'colabEditInput({type: "number", dataset: {cedf: "idle_custom"}, value: "2"})');
    await run(C, "colabSave(CED)");
    ok(calls.some(([u, b]) => u === "api/colab/pools/colab:boss/config" && b?.idle_release_s === 7200), "保存自定义 2 小时必须向后端传 idle_release_s=7200");

    // 3. 存量非预设值（300s）：打开即高亮「自定义」并回显 5 分钟，不静默改写原值
    const snapOld = structuredClone(snap);
    snapOld.colab_pools[0].idle_release_s = 300;
    const COld = mkCtx(ovSrc, snapOld, {hash: "#/colab/edit/colab%3Aboss", filename: "overview.js", fetch: mkFetch(snapOld.colab_pools[0]), me: bossMe});
    COld.RR = RR;
    run(COld, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hOld = el(COld, "drwp").innerHTML;
    has(hOld, 'class="on" data-ced="idle_preset" data-v="custom"');
    has(hOld, 'data-cedf="idle_custom" value="5"');
    ok(run(COld, "CED.form.idle_release_s === '300' && CED.idleUnit === 'm'"), "存量 300s 应保留原值并回显 5 分钟");

    // 4. 非池主只读态复用 colabKeepDurText
    const snapMem = structuredClone(snap);
    snapMem.colab_pools[0] = {...snapMem.colab_pools[0], is_owner: false, viewer_role: "member", actions: {}, idle_release_s: 3600};
    const CMem = mkCtx(ovSrc, snapMem, {hash: "#/colab/edit/colab%3Aboss", filename: "overview.js", me: memMe});
    CMem.RR = RR;
    run(CMem, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hMem = el(CMem, "drwp").innerHTML;
    has(hMem, 'data-colab-keep-ro="1"');
    has(hMem, "1 小时");
    has(hMem, "从热卡确认空闲开始计时，修改后下次同步生效。临期排空与任务异常不提前释卡；手动释卡、物理寿命到期，或全部控制链路失联满 1 小时且符合止损条件时仍可能停卡。");
    ok(!hMem.includes('data-ced="idle_preset"'), "非池主不得渲染可编辑预设按钮");

    // 5. 英文视图断言（预设、自定义、0 值警示、保卡说明、高级策略去重）
    const snapEn = structuredClone(snapDef);
    const CEn = mkCtx(ovSrc, snapEn, {hash: "#/colab/edit/colab%3Aboss", filename: "overview.js", fetch: mkFetch(snapEn.colab_pools[0]), me: {...bossMe, lang: "en", resolved_lang: "en"}});
    CEn.RR = RR;
    run(CEn, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hEn = el(CEn, "drwp").innerHTML;
    clean(hEn, "#2002 热卡保留（英文）");
    for (const lbl of ["Warm-GPU hold", "10 min", "1 h", "6 h", "24 h", "Custom", "Timeout 360m"]) has(hEn, lbl);
    has(hEn, "Starts when a warm GPU is confirmed idle; updates apply on next sync. Draining and job faults will not shorten it; manual release, physical lifetime limit, or 1h total control loss may still stop it.");
    await run(CEn, 'colabEditAct("idle_preset", {v: "custom"})');
    const hEnCus = el(CEn, "drwp").innerHTML;
    has(hEnCus, ">Min</button>");
    has(hEnCus, ">Hr</button>");
    run(CEn, 'colabEditInput({type: "number", dataset: {cedf: "idle_custom"}, value: "0"})');
    has(run(CEn, 'colabEditKeepSec(CED, true, "")'), "Setting 0 releases the GPU right after jobs finish; avoid when GPUs are scarce.");
    ok(!hEn.slice(hEn.indexOf('data-cedfold="adv"')).includes("Release after"), "英文高级策略摘要不得再包含 Release after");
  });

  ta("overview", "#1216 Colab 池成员邀请确认、接受填邮箱、三分区成员管理、分级 Drive 体检、退出与脱敏防串用", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    const calls = [];
    let accountEmail = "boss@example.test";
    let invs = structuredClone(snap._colab_invitations);
    let membersResp = structuredClone(snap._colab_members["colab:boss"]);

    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      const m = (o && o.method) || "GET";
      calls.push([m, u, body]);
      if (u === "api/hosts/external/candidates") {
        return {ok: true, status: 200, json: async () => ({candidates: [
          {name: "amy", role: "user"}, {name: "bob", role: "user"}, {name: "claire", role: "user"},
          {name: "helen", role: "user"}, {name: "kevin", role: "user"},
        ]})};
      }
      if (u === "api/account/google-email" && m === "GET") {
        return {ok: true, status: 200, json: async () => ({ok: true, google_email: accountEmail, revision: 1})};
      }
      if (u === "api/colab/pools") {
        return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(snap.colab_pools), invitations: structuredClone(invs)})};
      }
      if (u === "api/colab/invitations") {
        return {ok: true, status: 200, json: async () => ({ok: true, invitations: structuredClone(invs)})};
      }
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", is_owner: true, provider: {online: true, configured: true}, targets: [], grab: {tasks: []}})};
      }
      if (u === "api/colab/pools/colab:boss/members" && m === "GET") {
        return {ok: true, status: 200, json: async () => structuredClone(membersResp)};
      }
      if (u === "api/colab/pools/colab:dave/members/accept" && m === "POST") {
        accountEmail = body.google_email;
        invs = invs.filter(x => x.pool_id !== "colab:dave");
        snap.colab_invitation_count = invs.length;
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:dave", drive_share: {state: "grant_pending"}})};
      }
      if (u === "api/colab/pools/colab:erin/members/decline" && m === "POST") {
        invs = invs.filter(x => x.pool_id !== "colab:erin");
        snap.colab_invitation_count = invs.length;
        return {ok: true, status: 200, json: async () => ({ok: true})};
      }
      if (u === "api/colab/pools/colab:carol/members/leave" && m === "POST") {
        snap.colab_pools = snap.colab_pools.filter(x => x.pool_id !== "colab:carol");
        return {ok: true, status: 200, json: async () => ({ok: true})};
      }
      if (u === "api/colab/pools/colab:boss/members/add" && m === "POST") {
        membersResp.pending.push({invite_id: "inv-602", user: body.user, invited_at: snap.generated - 5, status: "pending"});
        return {ok: true, status: 200, json: async () => ({ok: true, invite_id: "inv-602", status: "pending"})};
      }
      if (u === "api/colab/pools/colab:boss/members/withdraw" && m === "POST") {
        membersResp.pending = membersResp.pending.filter(x => x.invite_id !== body.invite_id);
        return {ok: true, status: 200, json: async () => ({ok: true})};
      }
      if (u === "api/colab/pools/colab:boss/members/remove" && m === "POST") {
        membersResp.active = membersResp.active.filter(x => x.user !== body.user);
        return {ok: true, status: 200, json: async () => ({ok: true})};
      }
      if (u === "api/colab/pools/colab:boss/members/retry-share" && m === "POST") {
        return {ok: true, status: 200, json: async () => ({ok: true, state: "grant_pending"})};
      }
      if (u === "api/me") {
        return {ok: true, status: 200, json: async () => structuredClone(bossMe)};
      }
      return {ok: true, status: 200, json: async () => structuredClone(snap)};
    };

    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;
    page(C, "#/colab");
    await new Promise(r => setTimeout(r, 25));

    // 1. 导航红点与待接受邀请区（含 navModel）
    const navModelOut = run(C, 'navModel({kind: "colab"})');
    const colabNav = navModelOut.top.find(x => x.k === "colab");
    ok(colabNav && colabNav.bad >= 2 && colabNav.sub.includes("2 份邀请") && colabNav.full.includes("2 个待接受邀请"),
       "侧栏 Colab 池导航应计入并展示待接受邀请数：" + JSON.stringify(colabNav));

    const hMain = el(C, "view").innerHTML;
    clean(hMain, "#1216 #/colab 邀请与分级体检");
    has(hMain, 'data-colab-invitations="2"', "顶部应展示 2 条待接受邀请区");
    has(hMain, "Dave 共享 A100 池");
    has(hMain, "Erin 视觉训练池");

    // 2. 分级 Drive 授权徽标与状态映射：full / app_only / protocol=0 升级提示 / 成员 my_drive / external_access / 脱敏
    const hMineAll = hMain + snap.colab_pools.filter(x => x.is_owner).slice(1).map(x => page(C, `#/colab/mine/${encodeURIComponent(x.pool_id)}`)).join("");
    const hSharedMem = snap.colab_pools.filter(x => !x.is_owner).map(x => page(C, `#/colab/shared/${encodeURIComponent(x.pool_id)}`)).join("");
    clean(hSharedMem, "#1216 #/colab/shared 成员共享池");
    has(hMineAll, "Drive 完整授权");
    has(hMineAll, "Drive 已就绪");
    has(hMineAll, "待升级供给端");
    has(hSharedMem, 'data-colab-mydrive="colab:carol" data-share-state="shared"');
    ok(!hSharedMem.includes('class="colab-mydrive-bar is-ok" data-colab-mydrive="colab:carol"'), "shared 常态不再于顶部渲染大绿条");
    const carolDriveRow = (hSharedMem.match(/<div class="colab-cu-strip colab-drive-row[^"]*" data-colab-drive-row="colab:carol">[\s\S]*?<\/div>/) || [""])[0];
    has(carolDriveRow, "已共享", "shared 常态绿胶囊应融入左栏资源框 Drive 行");
    has(carolDriveRow, "https://drive.google.com/drive/folders/fld-carol-boss-1", "shared 态应在左栏资源框 Drive 行渲染次级安全 Drive 网页直链");
    has(carolDriveRow, "明细 →", "左栏资源框 Drive 行保留存储明细入口");
    page(C, "#/colab/shared/colab%3Acarol");
    run(C, 'popToggle("menu:colab-pool-more", "colab:carol"); render(false);');
    const hMemMore = el(C, "view").innerHTML;
    has(hMemMore, 'data-drw="#/colab/cu/colab%3Acarol"', "成员池顶栏更多菜单应含 CU 额度与扣费明细");
    has(hMemMore, 'data-drw="#/colab/events/colab%3Acarol"', "成员池顶栏更多菜单应含池事件");
    run(C, "popClose()");
    run(C, 'nav("#/colab/events/colab%3Acarol")');
    has(el(C, "drwp").innerHTML, "池事件", "成员应可打开池事件抽屉");
    run(C, "closeDrw()");
    page(C, "#/colab/shared/colab%3Acarol");
    ok(!hSharedMem.includes("data-compute-ai="), "shared 态顶栏不应再渲染泛用「复制给 AI」按钮");
    has(hSharedMem, 'class="copy-id sm" data-copy="colab:carol"', "shared 态顶栏应提供可点击复制的池 ID");
    has(hSharedMem, 'data-colab-mydrive="colab:frank"');
    has(hSharedMem, 'data-colab-ge-in="mem:colab:frank"', "needs_email 态应提供就地 Google 邮箱输入框而非硬跳账号页");
    has(hSharedMem, 'data-colab-mydrive="colab:grace"');
    has(hSharedMem, 'data-colab-ge-in="mem-fix:colab:grace"', "grant_failed(recipient_invalid) 应提供就地更新邮箱输入框");
    // 清单收起后，shared 态顶部不渲染大绿条，而 needs_email / grant_failed 异常态顶部仍渲染横幅
    ok(run(C, 'colabMyDriveStrip({pool_id: "colab:carol", is_owner: false, my_drive: {state: "shared", webViewLink: "https://drive.google.com/drive/folders/fld-1"}})') === "",
      "shared 常态 colabMyDriveStrip 应返回空串（已收编至底部 Drive 行）");
    has(run(C, 'colabMyDriveStrip({pool_id: "colab:frank", is_owner: false, my_drive: {state: "needs_email"}})'),
      'class="colab-mydrive-bar is-warn" data-colab-mydrive="colab:frank"', "needs_email 异常态顶部仍渲染横幅");
    has(run(C, 'colabMyDriveStrip({pool_id: "colab:grace", is_owner: false, my_drive: {state: "grant_failed", error_code: "recipient_invalid"}})'),
      'class="colab-mydrive-bar is-bad" data-colab-mydrive="colab:grace"', "grant_failed 异常态顶部仍渲染横幅");
    has(hSharedMem, "邮箱无效或未关联可用 Google 账号", "grant_failed(recipient_invalid) 应展示脱敏可读原因");
    ok(!hSharedMem.includes("去填 Google 邮箱"), "池内成员清单不再渲染硬跳 #/me 的「去填 Google 邮箱」链接");
    page(C, "#/colab");

    const extMeta = run(C, 'colabDriveShareMeta({state: "revoked", error_code: "external_access"})');
    ok(extMeta.badge === "外部访问提醒" && extMeta.text.includes("其他访问来源") && !extMeta.text.includes("全部访问均已取消"),
       "external_access 绝不可误报已取消全部访问：" + JSON.stringify(extMeta));
    const badLink = run(C, 'colabDriveShareMeta({state: "shared", webViewLink: "javascript:alert(1)"})');
    ok(badLink.webViewLink === null, "非 https://drive.google.com/ 链接必须被拒绝：" + JSON.stringify(badLink));
    const unkErr = run(C, 'colabDriveErrorText("raw_internal_trace_secret_token")');
    ok(!unkErr.includes("secret_token") && unkErr.includes("稍后重试"), "未知错误码必须收敛为固定中文脱敏文案：" + unkErr);
    has(run(C, 'colabDriveErrorText("policy")'), "组织共享策略", "policy 中文文案应明确提示组织共享策略");
    has(run(C, 't("colab.drive_err_recipient_invalid", undefined, {lang: "en"})'), "Google account", "recipient_invalid 英文文案应明确提示 Google 账号");
    has(run(C, 't("colab.drive_err_policy", undefined, {lang: "en"})'), "policy", "policy 英文文案应明确提示组织策略");
    for (const [code, badge] of Object.entries({
      network: "Drive 网络波动", rate_limit: "Drive 网络波动", setup_required: "Drive 待配置",
      login_required: "Drive 待配置", pending: "Drive 体检中", enable_pending: "Drive 体检中",
    })) {
      const meta = run(C, `colabDriveSetupMeta({drive_share_protocol: 1, drive_share_ready: false, drive_setup_code: "${code}"})`);
      ok(meta.badge === badge, code + " 应显示" + badge);
    }
    const setupApiDis = run(C, 'colabDriveSetupMeta({drive_share_protocol: 1, drive_share_ready: false, drive_setup_code: "api_disabled"})');
    has(setupApiDis.label, "Drive API", "api_disabled 应给出明确修复提示");

    // 3. 接受邀请弹窗预填邮箱、必填拦截、修改提交 & 拒绝邀请无需邮箱
    await run(C, 'colabPoolAct("inv-accept-open", {cpid: "colab:dave", iid: "inv-501"})');
    await new Promise(r => setTimeout(r, 20));
    const hPop = el(C, "view").innerHTML;
    clean(hPop, "#1216 接受邀请弹窗");
    has(hPop, 'data-cbinvf="accept"');
    has(hPop, "boss@example.test", "接受弹窗应预填本人 Google 邮箱");
    // 清空邮箱提交应被前端拦截
    run(C, 'POP.draft.ge = "   "');
    await run(C, 'colabInvAcceptSubmit("colab:dave", "inv-501")');
    ok(!calls.some(([m, u]) => m === "POST" && u.endsWith("/members/accept")), "未填邮箱时不得发送 accept 请求");
    has(run(C, "POP?.err || ''"), "Google 邮箱");
    // 填写新邮箱并提交
    run(C, 'POP.draft.ge = "boss.lab@example.test"');
    await run(C, 'colabInvAcceptSubmit("colab:dave", "inv-501")');
    const accCall = calls.find(([m, u]) => m === "POST" && u === "api/colab/pools/colab:dave/members/accept");
    ok(accCall && accCall[2]?.google_email === "boss.lab@example.test" && accCall[2]?.invite_id === "inv-501",
       "accept 应提交 invite_id 与 google_email");
    // 拒绝另一条邀请（无需邮箱）
    run(C, 'popToggle("colab", JSON.stringify(["inv-decline", "colab:erin", "inv-502"]), {route: location.hash})');
    await run(C, 'colabPoolAct("inv-decline", {cpid: "colab:erin", iid: "inv-502", cpYes: "1"})');
    const decCall = calls.find(([m, u]) => m === "POST" && u === "api/colab/pools/colab:erin/members/decline");
    ok(decCall && decCall[2]?.invite_id === "inv-502" && !("google_email" in decCall[2]), "decline 仅提交 invite_id 且不要求邮箱");

    // 4. 退出该池（非池主成员，空请求体 {}）
    const leaveSpec = run(C, 'colabLeavePoolSpec(D.colab_pools.find(x => x.pool_id === "colab:carol"))');
    ok(leaveSpec && leaveSpec.subPop.body().includes("立即取消") && leaveSpec.subPop.body().includes("保留"),
       "退出该池确认弹窗应明确算力立即取消且保留历史文件");
    run(C, 'popToggle("colab", JSON.stringify(["leave-pool", "colab:carol"]), {route: location.hash})');
    await run(C, 'colabPoolAct("leave-pool", {cpid: "colab:carol", cpYes: "1"})');
    const lvCall = calls.find(([m, u]) => m === "POST" && u === "api/colab/pools/colab:carol/members/leave");
    ok(lvCall && JSON.stringify(lvCall[2]) === "{}", "leave 必须发空对象 {}");

    // 5. 池主成员与邀请抽屉三分区（正式成员 / 待确认邀请 / 离池撤权）、邮箱不进 data-*/tip、权重不含待确认
    run(C, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 25));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#1216 池主三分区成员管理抽屉");
    has(hEdit, 'data-colab-active-sec="1"');
    has(hEdit, 'data-colab-pending-sec="1"');
    has(hEdit, 'data-colab-revocations-sec="1"');
    has(hEdit, "amy@example.test", "池主可见正式成员邮箱");
    has(hEdit, "helen", "待确认邀请区应展示 helen");
    has(hEdit, "ivan", "离池撤权区应展示 ivan");
    has(hEdit, "judy", "离池撤权区应展示 external_access 成员 judy");
    has(hEdit, "外部访问提醒", "external_access 应显式提示存在其他访问");
    ok(!/data-[a-z-]+="[^"]*@example\.test/.test(hEdit) && !/title="[^"]*@example\.test/.test(hEdit),
       "邮箱绝不可写入 data-* 属性或 title 提示");
    has(hEdit, "待接受");
    const wUsers = run(C, 'colabWeightRows(CED, D.colab_pools.find(x => x.pool_id === "colab:boss"), "boss").rows.map(r => r.user)');
    ok(!wUsers.includes("helen") && wUsers.includes("amy") && wUsers.includes("bob"),
       "权重编辑草稿只能包含正式成员，绝不含 pending 邀请：" + JSON.stringify(wUsers));

    // 发送新邀请、撤回邀请、重试共享、移除成员
    run(C, 'CED.inviteDraft = ["kevin"]');
    const wUsers2 = run(C, 'colabWeightRows(CED, D.colab_pools.find(x => x.pool_id === "colab:boss"), "boss").rows.map(r => r.user)');
    ok(!wUsers2.includes("kevin"), "邀请草稿成员绝不可进入权重表");
    await run(C, 'colabEditAct("send-invites")');
    ok(calls.some(([m, u, b]) => m === "POST" && u === "api/colab/pools/colab:boss/members/add" && b?.user === "kevin"));
    run(C, 'popToggle("colab", JSON.stringify(["withdraw-invite", "colab:boss", "inv-601"]), {route: location.hash})');
    await run(C, 'colabEditAct("withdraw-invite", {iid: "inv-601", u: "helen", cpYes: "1"})');
    ok(calls.some(([m, u, b]) => m === "POST" && u === "api/colab/pools/colab:boss/members/withdraw" && b?.invite_id === "inv-601"));
    await run(C, 'colabEditAct("retry-share", {u: "bob"})');
    ok(calls.some(([m, u, b]) => m === "POST" && u === "api/colab/pools/colab:boss/members/retry-share" && b?.user === "bob"));
    run(C, 'popToggle("colab", JSON.stringify(["remove-member", "colab:boss", "claire"]), {route: location.hash})');
    await run(C, 'colabEditAct("remove-member", {u: "claire", cpYes: "1"})');
    ok(calls.some(([m, u, b]) => m === "POST" && u === "api/colab/pools/colab:boss/members/remove" && b?.user === "claire"));

    // 6. 管理员只读视角（非池主管理员打开他人的池）：可读成员邮箱/状态，不渲染邀请/撤回/移除/重试写按钮
    const roFetch = async (u, o) => {
      if (u === "api/colab/pools/colab:carol/members") {
        return {ok: true, status: 200, json: async () => ({
          ok: true, pool_id: "colab:carol", owner: "carol", is_owner: false, read_only: true,
          drive_share_ready: true, drive_scope_level: "full", drive_setup_code: "ready", drive_share_protocol: 1,
          active: [
            {user: "carol", role: "owner", weight: 1.0, google_email: "carol@example.test", drive_share: null},
            {user: "boss", role: "member", weight: 1.0, google_email: "boss@example.test", drive_share: {state: "grant_failed", error_code: "rate_limited", can_retry: true}},
          ],
          pending: [{invite_id: "inv-801", user: "zoe", invited_at: snap.generated - 60, status: "pending"}],
          revocations: [],
        })};
      }
      return fakeFetch(u, o);
    };
    const snapRO = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    const CRO = mkCtx(ovSrc, snapRO, {hash: "#/colab", filename: "overview.js", fetch: roFetch, me: bossMe});
    CRO.RR = RR;
    run(CRO, 'nav("#/colab/edit/colab%3Acarol")');
    await new Promise(r => setTimeout(r, 25));
    const hROSettings = el(CRO, "drwp").innerHTML;
    ok(!hROSettings.includes("carol@example.test") && !hROSettings.includes('data-colab-mem-sec="1"'),
      "管理员查看综合 settings 抽屉不应重复渲染成员管理区或邮箱");
    run(CRO, 'nav("#/colab/edit/colab%3Acarol/members")');
    await new Promise(r => setTimeout(r, 25));
    const hRO = el(CRO, "drwp").innerHTML;
    clean(hRO, "#1216 管理员只读成员视角");
    ok(!hRO.includes("carol@example.test"), "非池主管理员不得查看成员邮箱（#1750 PR-1/PR-2）");
    ok(!hRO.includes('data-ced="send-invites"') && !hRO.includes('data-ced="withdraw-invite"') && !hRO.includes('data-ced="remove-member"') && !hRO.includes('data-ced="retry-share"'),
       "管理员只读视角不得渲染邀请/撤回/移除/重试写按钮");

    // 7. 普通成员视角脱敏：绝不请求 /members，绝不泄露他人邮箱，且零池态仍可见待接受邀请
    const memCalls = [];
    const memFetch = async u => {
      memCalls.push(u);
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [], invitations: [
        {invite_id: "inv-901", pool_id: "colab:boss", label: "Boss 池", invited_at: snap.generated - 30, status: "pending"},
      ]})};
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: null, revision: 0})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const emptyMemSnap = JSON.parse(JSON.stringify(snap));
    emptyMemSnap.colab_pools = [];
    emptyMemSnap.colab_invitation_count = 1;
    emptyMemSnap._colab_invitations = [];
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const CMemEmpty = mkCtx(ovSrc, emptyMemSnap, {hash: "#/colab", filename: "overview.js", fetch: memFetch, me: amyMe});
    CMemEmpty.RR = RR;
    page(CMemEmpty, "#/colab");
    await new Promise(r => setTimeout(r, 25));
    const hMemEmpty = el(CMemEmpty, "view").innerHTML;
    clean(hMemEmpty, "#1216 无池普通成员待接受邀请");
    has(hMemEmpty, 'data-colab-invitations="1"', "即使当前无任何可用池，仍须清晰展示待接受邀请");
    has(hMemEmpty, "Boss 池");
    ok(!memCalls.some(u => u.includes("/members")), "普通成员绝不应调用 /members 接口");
    ok(!hMemEmpty.includes("boss@example.test"), "普通成员页面绝不可泄露他人邮箱");

    // 8. 切账号 / 权限变化缓存清理、接受弹窗异步预填竞态（含聚焦 editing() 拦截与不覆盖手改）与 XSS 防护
    // 8a. 异步竞态：弹窗打开且输入框聚焦导致 render(false) 被 editing() 跳过时，后返回的 google_email 仍即时回填且不覆盖用户手改
    let resolveLateEmail = null;
    const raceSnap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    const CRace = mkCtx(ovSrc, raceSnap, {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/account/google-email") {
        return new Promise(r => { resolveLateEmail = email => r({ok: true, status: 200, json: async () => ({ok: true, google_email: email, revision: 1})}); });
      }
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [], invitations: structuredClone(raceSnap._colab_invitations)})};
      return {ok: true, status: 200, json: async () => structuredClone(raceSnap)};
    }, me: bossMe});
    CRace.RR = RR;
    page(CRace, "#/colab");
    await new Promise(r => setTimeout(r, 10));
    await run(CRace, 'colabPoolAct("inv-accept-open", {cpid: "colab:dave", iid: "inv-501"})');
    const fakeInp = {value: ""};
    CRace.__fakeInp = fakeInp;
    run(CRace, `(() => {
      const origGet = document.getElementById.bind(document);
      document.getElementById = id => id === "cbinv-ge" ? __fakeInp : origGet(id);
      const origRender = render;
      render = how => { if (how === false) return; return origRender(how); };
    })()`);
    ok(typeof resolveLateEmail === "function", "打开接受弹窗应触发延迟的 GET api/account/google-email");
    resolveLateEmail("late.boss@example.test");
    await new Promise(r => setTimeout(r, 15));
    ok(fakeInp.value === "late.boss@example.test" && run(CRace, 'POP?.draft?.ge') === "late.boss@example.test",
       "即使 render(false) 被聚焦 editing() 跳过，延迟回包的 google_email 仍必须同步回填输入框与草稿：" + fakeInp.value);
    // 若用户已手改（touched=true 或输入框已有值），后到回包绝不覆盖
    fakeInp.value = "typed.by.user@example.test";
    run(CRace, 'POP.touched = true; POP.draft.ge = "typed.by.user@example.test"; accSyncGoogleEmailInputs("other@example.test");');
    ok(fakeInp.value === "typed.by.user@example.test" && run(CRace, 'POP.draft.ge') === "typed.by.user@example.test",
       "用户已手改邮箱时不得被异步回包覆盖");

    // 8b. 窄屏布局防回归：邀请行与抽屉成员行改用 CSS Grid（零像素 flex-basis），杜绝纵向堆叠时撑出 180-220px 空白
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    ok(!/\.colab-inv-main\s*\{[^}]*flex:\s*\d+\s+\d+\s+\d+px/.test(ovCss) && !/\.colab-mem-info\s*\{[^}]*flex:\s*\d+\s+\d+\s+\d+px/.test(ovCss),
       ".colab-inv-main 与 .colab-mem-info 不得使用像素 flex-basis，避免窄屏纵向布局撑出多余高度");
    has(ovCss, ".colab-inv-row { display: grid; grid-template-columns: minmax(0, 1fr) auto;");
    has(ovCss, ".colab-mem-row { display: grid; grid-template-columns: minmax(0, 1fr) auto;");
    has(ovCss, "@media (max-width: 640px) {\n  .colab-inv-row, .colab-mem-row, .colab-leave-row { grid-template-columns: minmax(0, 1fr);");

    // 8c. P2 #1225 回归：离开 #/colab 后 /overview.json 推送邀请数变化须立即同步红点与缓存失效，切回 #/colab 立刻重新拉取，接受/拒绝后不倒退
    let snapInv = 0;
    let liveInvs = [];
    let livePoolsCalls = 0;
    const invSyncSnap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    invSyncSnap.colab_pools = [];
    invSyncSnap.colab_invitation_count = 0;
    invSyncSnap.access = {own: ["proj-a"], hosts: [], pools: []};
    delete invSyncSnap._colab_invitations;
    const CSync = mkCtx(ovSrc, invSyncSnap, {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      const m = (o && o.method) || "GET";
      if (u === "overview.json") {
        const next = structuredClone(invSyncSnap);
        next.generated += 10 + livePoolsCalls;
        next.colab_invitation_count = snapInv;
        return {ok: true, status: 200, headers: new Map(), json: async () => next};
      }
      if (u === "api/colab/pools") {
        livePoolsCalls += 1;
        return {ok: true, status: 200, json: async () => ({ok: true, pools: [], invitations: structuredClone(liveInvs)})};
      }
      if (u === "api/colab/pools/colab:dave/members/accept" && m === "POST") {
        liveInvs = [];
        snapInv = 0;
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:dave"})};
      }
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: "amy@example.test", revision: 1})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: amyMe});
    CSync.RR = RR;
    page(CSync, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    ok(run(CSync, "colabInvitationCount()") === 0 && livePoolsCalls === 1, "首次访问 #/colab 缓存 invitations=[]");
    // 切到总览页，服务端推新邀请 colab_invitation_count=1
    page(CSync, "#/");
    snapInv = 1;
    liveInvs = [{invite_id: "inv-sync-1", pool_id: "colab:dave", label: "Dave 同步测试池", invited_at: snap.generated, status: "pending"}];
    await run(CSync, "poll()");
    const nav1 = run(CSync, 'navModel({kind: "home"}).top.find(x => x.k === "colab")');
    ok(run(CSync, "colabInvitationCount()") === 1 && nav1?.bad === 1 && nav1?.sub.includes("1 份邀请"),
       "离开 #/colab 后快照新增邀请必须立刻点亮导航红点：" + JSON.stringify(nav1));
    ok(run(CSync, "COLAB_LIVE.invitations === null"), "非 #/colab 页收到邀请数变化应立即清空陈旧缓存");
    // 邀请被池主撤回：快照变为 0 -> 红点立刻消失
    snapInv = 0;
    liveInvs = [];
    await run(CSync, "poll()");
    const nav0 = run(CSync, 'navModel({kind: "home"}).top.find(x => x.k === "colab")');
    ok(run(CSync, "colabInvitationCount()") === 0 && nav0?.bad === 0,
       "离开 #/colab 后快照撤回邀请必须立刻消除导航红点：" + JSON.stringify(nav0));
    // 再推 1 条新邀请后切回 #/colab：不得展示陈旧空缓存，必须立即触发新鲜拉取
    snapInv = 1;
    liveInvs = [{invite_id: "inv-sync-2", pool_id: "colab:dave", label: "Dave 同步测试池", invited_at: snap.generated, status: "pending"}];
    await run(CSync, "poll()");
    const callsBeforeBack = livePoolsCalls;
    page(CSync, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    ok(livePoolsCalls > callsBeforeBack, "切回 #/colab 必须触发新鲜拉取，不得沿用 15 秒陈旧空缓存");
    has(el(CSync, "view").innerHTML, "Dave 同步测试池", "切回 #/colab 后应立即渲染最新邀请");
    // 在 #/colab 接受邀请后，计数与列表立刻清零且不被旧快照倒退
    await run(CSync, 'colabPoolAct("inv-accept-open", {cpid: "colab:dave", iid: "inv-sync-2"})');
    run(CSync, 'POP.draft.ge = "amy@example.test"');
    await run(CSync, 'colabInvAcceptSubmit("colab:dave", "inv-sync-2")');
    await new Promise(r => setTimeout(r, 20));
    ok(run(CSync, "colabInvitationCount()") === 0 && run(CSync, "colabInvitationsList().length") === 0,
       "接受邀请后计数与列表应立即归零且不被旧快照倒退");

    run(C, 'colabClearSensitive();');
    ok(run(C, 'COLAB_LIVE.invitations === null && Object.keys(COLAB_LIVE.myDriveByPool).length === 0 && CED === null'),
       "colabClearSensitive 必须彻底清空邀请、my_drive 与编辑抽屉缓存");
    const evilInvSnap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    evilInvSnap.colab_pools[0].label = "恶意池" + BAD;
    const CEvil = mkCtx(ovSrc, evilInvSnap, {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: evilInvSnap.colab_pools, invitations: [
        {invite_id: "inv-999", pool_id: "colab:evil", label: "恶意邀请" + BAD, invited_at: snap.generated, status: "pending"},
      ]})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: bossMe});
    CEvil.RR = RR;
    page(CEvil, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    clean(el(CEvil, "view").innerHTML, "#1216 恶意字符转义");
  });

  ta("overview", "#1219 Colab 池全自动三段 Drive 同步：同步就绪/未就绪、排队阻塞、热卡多阶段、项目页 AI 优先取回、权限双序与脱敏", async () => {
    const ovSnap = JSON.parse(JSON.stringify(J("overview_colab_auto_sync.json")));
    const pjSnap = JSON.parse(JSON.stringify(J("project_colab_auto_sync.json")));
    const bossMe = {...ADMIN_ME, name: "boss", account: true};
    const amyMe = {name: "amy", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};

    // 1. 池主视角 #/colab：自动同步已就绪、仅共享未开自动同步提示、排队 4 种阻塞原因与 preparing、热卡正常上传不误报抢救
    const livePoolsBoss = structuredClone(ovSnap.colab_pools);
    const COwn = mkCtx(ovSrc, structuredClone(ovSnap), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(livePoolsBoss), invitations: []})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: bossMe});
    COwn.RR = RR;
    page(COwn, "#/colab");
    await new Promise(r => setTimeout(r, 25));
    const hOwn = el(COwn, "view").innerHTML;
    const hOwnAll = hOwn + ovSnap.colab_pools.filter(x => x.is_owner).slice(1).map(x => page(COwn, `#/colab/mine/${encodeURIComponent(x.pool_id)}`)).join("");
    clean(hOwn, "#1219 池主 #/colab");
    has(hOwnAll, "自动同步已就绪", "sync_protocol=1 且 drive_sync_ready=true 应展示自动同步已就绪徽标");
    has(hOwnAll, "自动同步待配置", "仅共享就绪但 drive_sync_ready=false 时应提示远端自动同步需纯 Python Drive 完整授权");
    has(hOwn, 'data-colab-drive-stage="preparing"', "热卡应展示 preparing 阶段");
    has(hOwn, 'data-colab-drive-stage="pushing_ckpt"', "热卡应展示 pushing_ckpt 阶段");
    has(hOwn, 'data-colab-drive-stage="pushing_out"', "热卡应展示 pushing_out 阶段");
    has(hOwn, "上传产物中", "正常上传应显示上传产物中");
    // 确认 pushing_out 对应卡片未误标为红色抢救
    const outCardIdx = hOwn.indexOf("pool-boss-out");
    const outCardSeg = hOwn.slice(outCardIdx, outCardIdx + 1200);
    has(outCardSeg, "上传产物中");
    ok(!outCardSeg.includes("结果抢救中"), "正常 pushing_out 热卡绝不可误报红色结果抢救中");
    // 排队阻塞 4 原因与 preparing 均清晰可见，且他人匿名行不泄露
    has(hOwn, "准备输入中");
    has(hOwn, "待目录共享");
    has(hOwn, "同步参数无效");
    has(hOwn, "需完整授权");
    has(hOwn, "等同步恢复");
    const hShared = page(COwn, "#/colab/shared");
    ok(!hShared.includes("data-compute-ai="), "成员共享池顶栏不应再渲染泛用「复制给 AI」按钮");
    has(hShared, 'class="copy-id sm" data-copy="colab:carol"', "成员共享池顶栏应提供可点击复制的池 ID");
    has(hShared, "打开 Drive ↗", "次级仍保留打开 Drive 网页链接");
    run(COwn, 'popToggle("menu:colab-pool-more", "colab:carol", {route: location.hash}); render(false);');
    has(el(COwn, "view").innerHTML, "复制推代码命令", "成员「更多 ▾」菜单应收纳复制推代码命令入口");
    run(COwn, 'popClose(); render(false);');

    // 2. 撤权 / my_drive 消失后刷新：绝不从旧快照补回已缺失链接
    const carolLive = livePoolsBoss.find(x => x.pool_id === "colab:carol");
    carolLive.my_drive = {state: "revoked", error_code: null, can_retry: false};
    await run(COwn, "colabEnsureLive(true)");
    await new Promise(r => setTimeout(r, 15));
    const hRevoked = el(COwn, "view").innerHTML;
    clean(hRevoked, "#1219 撤权后刷新");
    ok(!hRevoked.includes("fld-carol-sync-1"), "撤权后绝不可从旧快照残留或补回目录链接");

    // 3. 权限双序校验：管理员先读后成员读、成员先读后管理员读均不串号不漏池主内部 drive_stage
    const memberSnap = structuredClone(ovSnap);
    memberSnap.colab_pools = [structuredClone(ovSnap.colab_pools[0])];
    memberSnap.colab_pools[0].is_owner = false;
    memberSnap.colab_pools[0].my_drive = {
      state: "shared", folder_id: "fld-amy-1",
      webViewLink: "https://drive.google.com/drive/folders/fld-amy-1",
    };
    for (const wc of memberSnap.colab_pools[0].warm_cards) {
      delete wc.drive_stage; delete wc.guard_state; delete wc.result_state; delete wc.rescue_until;
    }
    const CMem = mkCtx(ovSrc, structuredClone(memberSnap), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(memberSnap.colab_pools), invitations: []})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: amyMe});
    CMem.RR = RR;
    page(CMem, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const hMem = el(CMem, "view").innerHTML;
    clean(hMem, "#1219 成员视角 #/colab");
    ok(!hMem.includes("data-colab-drive-stage="), "成员视角热卡绝不展示池主内部 drive_stage");
    ok(!hMem.includes("data-compute-ai="), "成员视角顶栏不应再展示泛用「复制给 AI」按钮");
    has(hMem, 'class="copy-id sm" data-copy="colab:boss"', "成员视角顶栏应提供可点击复制的池 ID");
    has(hMem, "fld-amy-1", "成员可见本人共享目录链接");
    ok(!hMem.includes("fld-carol-sync-1"), "成员视角绝不残留管理员缓存链接");

    // 4. 项目页（page.js）：drive_result 全 10 态渲染、AI 优先复制按钮、失败仍可交付、非本人/撤权/换号零泄露、普通任务无按钮
    const CPj = pjCtx(structuredClone(pjSnap), EVN);
    run(CPj, 'LS.set("filter", "all"); SS.set("jobsOpen", true); render();');
    const hPj = el(CPj, "app").innerHTML;
    clean(hPj, "#1219 项目页 drive_result");
    has(hPj, 'data-cdr-fetch="101"', "本人已确认任务应优先渲染 AI 取回复制按钮");
    has(hPj, 'data-cdr-web="101"', "本人已确认任务次级应渲染打开 Drive 网页链接");
    has(hPj, "复制给 AI 取回");
    has(hPj, "打开 Drive");
    has(hPj, 'data-cdr-fetch="102"', "失败但已确认交付日志/产物的任务同样应提供取回入口");
    has(hPj, 'data-cdr-state="pushing_out"', "运行中上传产物阶段应清晰展示");
    has(hPj, 'data-cdr-state="pushing_ckpt"', "运行中保存断点阶段应清晰展示");
    has(hPj, 'data-cdr-state="preparing"', "准备输入阶段应清晰展示");
    has(hPj, 'data-cdr-state="rescuing"', "抢救中应展示状态与错误说明");
    has(hPj, 'data-cdr-state="expired"', "窗口到期应标交付未确认而非成功");
    has(hPj, "交付未确认");
    has(hPj, 'data-cdr-state="not_started"', "准备未启动应展示状态");
    has(hPj, 'data-cdr-state="off"', "关闭同步任务应标已关同步");
    // 脱敏任务（110，非本人/撤权/换号，confirmed 但无链接/命令）：仅状态徽标，零取回按钮与链接
    has(hPj, 'data-cdr="110"');
    ok(!hPj.includes('data-cdr-fetch="110"') && !hPj.includes('data-cdr-web="110"'),
       "非本人、撤权或换号任务绝不可渲染取回命令按钮或拼接 Drive 链接");
    // 普通旧记录（111，无 drive_result）：不渲染任何 cdr 容器
    ok(!hPj.includes('data-cdr="111"'), "无 drive_result 的普通或旧记录不应画交付区块或取回按钮");

    // 5. 项目页切换尝试 / 撤权更新快照（setData）：旧链接立即清除绝不回填
    const pjRevoked = structuredClone(pjSnap);
    pjRevoked.jobs[0].attempt_id = "att-101-v2";
    pjRevoked.jobs[0].drive_result = {state: "confirmed", confirmed_at: pjSnap.generated - 10};
    run(CPj, `setData(${JSON.stringify(pjRevoked)}); render();`);
    const hPjRev = el(CPj, "app").innerHTML;
    clean(hPjRev, "#1219 项目页撤权/换尝试");
    ok(!hPjRev.includes("fld-run-101") && !hPjRev.includes('data-cdr-fetch="101"'),
       "换尝试或撤权后必须彻底清掉旧取回命令与旧直链");

    // 6. 非安全 Drive URL 拦截 + 恶意 XSS 字符转义 + 窄屏 CSS 防回归
    const unsafeHtml = run(CPj, `colabDriveResultHtml({
      job_id: 999,
      drive_result: {
        state: "confirmed",
        folder_id: "fld-999",
        webViewLink: "javascript:alert(1)",
        fetch_command: "labmon colab drive fetch colab:boss --job 999 " + ${JSON.stringify(BAD)},
        relative_dir: "projects/" + ${JSON.stringify(BAD)},
      },
    })`);
    clean(unsafeHtml, "#1219 drive_result XSS 与非法 URL");
    ok(!unsafeHtml.includes("javascript:") && !unsafeHtml.includes('data-cdr-web="999"'),
       "非 https://drive.google.com/ 链接必须拦截，且前端绝不根据 folder_id 拼接 Drive URL");
    has(unsafeHtml, 'data-cdr-fetch="999"', "合法 fetch_command 经转义后保留");

    const pgCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/page.css"), "utf8");
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    ok(!/\.cdr-[a-z-]+\s*\{[^}]*flex:\s*\d+\s+\d+\s+\d+px/.test(pgCss) && !/\.cdr-[a-z-]+\s*\{[^}]*flex:\s*\d+\s+\d+\s+\d+px/.test(ovCss),
       ".cdr-* 不得使用像素 flex-basis，防窄屏纵向留白");
    const legRule = (ovCss.match(/\.ph-leg-scroll\s*\{[^}]*\}/) || [""])[0];
    has(legRule, "flex-wrap: wrap;", "#1234 桌面与窄屏趋势图图例行统一允许自动换行不裁切");
    has(legRule, "overflow-x: visible;", "#1234 趋势图图例行统一 overflow-x: visible");
    ok(!legRule.includes("flex-wrap: nowrap"), "#1234 .ph-leg-scroll 不得再设 flex-wrap: nowrap");
  });

  ta("overview", "#1229 Colab 池 GUI 瘦身、名实一致、分角色实时上手清单、AI 优先体检、首页联动、成员回收站只读与全量问号指引", async () => {
    const ovSnap = JSON.parse(JSON.stringify(J("overview_colab_auto_sync.json")));
    const bossMe = {...ADMIN_ME, name: "boss", account: true};
    const newUserMe = {
      name: "zoe", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false,
      entry: "lan", entry_name: "内网", own: [], hosts: [], pools: [], tokens: [], scopes: ["read", "project"],
    };

    ovSnap._colab_host["colab:boss"].grab.tasks = [];
    // 1. 池卡顶栏按钮克制（池主外提「自动抢卡 + 设置 + 更多 ▾」3 按钮；成员「复制给 AI 使用此池 + 更多 ▾」<=2 按钮）+ 名实一致 + 去黑话
    const COwn = mkCtx(ovSrc, structuredClone(ovSnap), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(ovSnap.colab_pools), invitations: []})};
      if (u.endsWith("/host")) return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", is_owner: true, provider: {online: true, configured: true}, targets: [], grab: {tasks: [], history: [], settings: {interval_s: 30, default_wait_h: null}}})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: bossMe});
    COwn.RR = RR;
    page(COwn, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const hOwn = el(COwn, "view").innerHTML;
    clean(hOwn, "#1229 池主 #/colab");
    ok(!hOwn.includes("自动申请记录"), "全页不得再出现名实不符的「自动申请记录」");
    ok(!hOwn.includes("0600 落盘") && !hOwn.includes("serviceusage.services.use"),
      "界面文案不得暴露工程/算法黑话");
    const orderedPools = [...ovSnap.colab_pools.filter(x => x.is_owner), ...ovSnap.colab_pools.filter(x => !x.is_owner)];
    const hBothOwn = orderedPools.map(p => page(COwn, `#/colab/${p.is_owner ? "mine" : "shared"}/${encodeURIComponent(p.pool_id)}`)).join("");
    const topActBlocks = [...hBothOwn.matchAll(/<span class="colab-top-acts">([\s\S]*?)<\/span>/g)].map(m => m[1]);
    ok(topActBlocks.length === ovSnap.colab_pools.length, `每张池卡均应有统一 .colab-top-acts 容器，实际 ${topActBlocks.length}`);
    orderedPools.forEach((poolItem, idx) => {
      const blk = topActBlocks[idx];
      const btnCnt = (blk.match(/<button\b/g) || []).length;
      const canAdmMem = !poolItem.is_owner && poolItem.shared && run(COwn, `colabCanManageWeights(${JSON.stringify(poolItem)})`);
      const limit = poolItem.is_owner || canAdmMem ? 3 : 2;
      ok(btnCnt <= limit, `池卡顶栏按钮数须 <= ${limit}，实际 ${btnCnt}：${blk}`);
      ok(!blk.includes("data-compute-ai=") && !blk.includes(">复制给 AI<"), `池卡顶栏不应再渲染泛用「复制给 AI」按钮：${blk}`);
      has(blk, run(COwn, 'icon("zap")') + "抢卡策略</button>");
      if (poolItem.is_owner) {
        const memTxt = poolItem.shared || (poolItem.members || []).length >= 2 || Number(poolItem.pending_invites_count || 0) > 0 || Number(poolItem.revocations_count || 0) > 0 ? "成员" : "邀请成员";
        has(blk, run(COwn, 'icon("users")') + memTxt + "</button>");
        ok(!blk.includes(">设置</button>"), `池主低频「设置」应收进更多菜单：${blk}`);
        const iMem = blk.indexOf(`>${memTxt}<`), iGrab = blk.indexOf(">抢卡策略<"), iMore = blk.indexOf("更多");
        ok(iMem >= 0 && iGrab > iMem && iMore > iGrab,
          `池主池卡顶栏须按 [${memTxt}] [抢卡策略] [更多 ▾] 排布：${blk}`);
      } else if (canAdmMem) {
        has(blk, run(COwn, 'icon("users")') + "成员</button>");
        const iMem = blk.indexOf(">成员<"), iGrab = blk.indexOf(">抢卡策略<"), iMore = blk.indexOf("更多");
        ok(iMem >= 0 && iGrab > iMem && iMore > iGrab,
          `非池主管理员共享池顶栏须按 [成员] [抢卡策略] [更多 ▾] 排布：${blk}`);
      } else {
        ok(!blk.includes(">邀请成员<") && !blk.includes(">成员<"), `普通成员池卡顶栏不外露「成员」按钮：${blk}`);
        const iGrab = blk.indexOf(">抢卡策略<"), iMore = blk.indexOf("更多");
        ok(iGrab >= 0 && iMore > iGrab, `普通成员池卡顶栏须按 [抢卡策略] [更多 ▾] 排布：${blk}`);
      }
    });
    // 池主展开「更多 ▾」菜单应包含「设置」并指向原编辑抽屉
    page(COwn, "#/colab/mine/colab%3Aboss");
    run(COwn, 'popToggle("menu:colab-pool-more", "colab:boss", {route: location.hash}); render(false);');
    const bossMoreHtml = el(COwn, "view").innerHTML;
    has(bossMoreHtml, 'data-drw="#/colab/edit/colab%3Aboss"', "池主「更多 ▾」菜单应包含设置抽屉入口");
    has(bossMoreHtml, "订阅、云盘同步与本机供给端", "池主「更多 ▾」菜单应展示设置项说明");
    has(bossMoreHtml, "复制给 AI 配好供给端", "池主「更多 ▾」菜单应保留「复制给 AI 配好供给端」一次性运维入口");
    run(COwn, 'popClose(); render(false);');
    const topHdBlocks = [...hBothOwn.matchAll(/<div class="chd wrap pool-top-hd">([\s\S]*?)<\/div>/g)].map(m => m[1]);
    ok(topHdBlocks.length === ovSnap.colab_pools.length, `每张池卡均应有 .pool-top-hd`);
    for (const hd of topHdBlocks) {
      ok(hd.indexOf('data-help="colab_overview"') > 0 && hd.indexOf('data-help="colab_overview"') < hd.indexOf('class="copy-id'), "池名旁应说明如何提交实验，紧接可点击复制的池 ID");
      const badgeCnt = (hd.match(/class="badge\b/g) || []).length;
      ok(badgeCnt <= 1, `池卡顶栏最多保留 1 个核心状态标识（防药丸堆砌），实际 ${badgeCnt}：${hd}`);
    }
    has(hBothOwn, 'data-help="colab_cu"', "CU 摘要行应保留 CU 说明问号");
    // 池主正常新鲜态左栏不裸露同步按钮
    const bossCard = hOwn.slice(hOwn.indexOf('data-colab-pool="colab:boss"'));
    ok(!bossCard.includes('class="btn mini-btn colab-sync-btn"'), "正常新鲜态左栏不应裸露同步按钮");
    page(COwn, "#/colab");
    // 池主编辑抽屉：本机供给端与 Drive 体检默认 AI 提示词优先，手动命令锁进折叠框
    run(COwn, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 20));
    const hEdit = el(COwn, "drwp").innerHTML;
    clean(hEdit, "#1229 池主编辑抽屉");
    has(hEdit, 'data-colab-prov-sec="1"');
    has(hEdit, "复制给 AI 自动处理");
    has(hEdit, "不用 AI，手动命令与令牌管理");
    ok(!hEdit.includes("SSH 私钥"), "Colab 编辑抽屉不应出现无关的 SSH 私钥免责声明");
    has(hEdit, 'data-help="colab_guard"');
    has(hEdit, 'data-help="colab_cap"');
    has(hEdit, 'data-help="colab_policy"');
    const provPart = hEdit.slice(hEdit.indexOf('data-colab-prov-sec="1"'));
    const provHd = provPart.slice(0, provPart.indexOf("</div>"));
    ok(!provHd.includes('data-help="colab_auto_sync"'), "本机供给端标题不得再重复挂载 colab_auto_sync");
    ok(provPart.indexOf("复制给 AI 自动处理") < provPart.indexOf("不用 AI，手动命令与令牌管理"),
      "编辑抽屉供给端与 Drive 体检区必须将 AI 提示词主按钮放在手动命令折叠框之前");
    // 成员与邀请抽屉保留成员邀请与独立权重问号提示
    run(COwn, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 20));
    const hMemDrw = el(COwn, "drwp").innerHTML;
    clean(hMemDrw, "#1229/#1426 池主成员抽屉");
    has(hMemDrw, 'data-help="colab_invite_drive"');
    has(hMemDrw, 'data-help="colab_weights"');
    // 抢卡抽屉名实一致：机型与巡检 + 当前抢卡任务 + 近期抢卡记录
    run(COwn, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 20));
    const hGrab = el(COwn, "drwp").innerHTML;
    clean(hGrab, "#1229 抢卡抽屉");
    has(hGrab, "机型与巡检");
    has(hGrab, "当前抢卡任务");
    has(hGrab, "近期抢卡记录");
    has(hGrab, "保存抢卡策略");
    const grabHead = hGrab.split("</header>")[0];
    has(grabHead, 'data-help="colab_queue_grab"');
    has(grabHead, "限定允许开启的机型与默认顺位，有排队自动按需申请");
    const emptyQueueHasCopy = html => /colab-queue-empty[^>]*>(?:(?!<\/div>)[\s\S])*?data-copy=/.test(html);
    ok(!emptyQueueHasCopy(bossCard) && !emptyQueueHasCopy(hGrab), "有排队但尚未发起申请时不展示空态复制入口");
    run(COwn, 'Object.assign(D.colab_pools[0], {waiting:[],waiting_total:0}); render(false);');
    ok(!emptyQueueHasCopy(el(COwn, "view").innerHTML), "空队列不应再展示泛用「复制给 AI」入口");
    ok(!emptyQueueHasCopy(el(COwn, "drwp").innerHTML), "抢卡抽屉空态不应再展示泛用「复制给 AI」入口");
    ok(!el(COwn, "view").innerHTML.includes("请把后续实验提交到"), "空队列不应再含旧的全量迁移文案");
    const readOnly = run(COwn, 'CGRAB.data.is_owner = false; CGRAB.data.actions = {}; D.colab_pools[0].is_owner = false; colabGrabDrawer("colab:boss")');
    ok(!emptyQueueHasCopy(readOnly), "成员抢卡抽屉空态也不应展示泛用「复制给 AI」入口");
    ok(!readOnly.includes('data-cgrab="save-cfg"'), "成员不能保存配置");
    ok(!run(COwn, 'colabQueueSec({is_owner:true,pool_id:"colab:boss",waiting_total:1},new Map())').includes("data-copy"), "有排队但无明细时不展示空态入口");

    // 2. 池主 Drive 体检未就绪提示条（已跑过任务的老池主，4 步清单已收起或步骤 3 提示）：默认主按钮走 AI 提示词 + 折叠手动命令
    const partialOnly = structuredClone(ovSnap.colab_pools[1]);
    partialOnly.is_owner = true;
    partialOnly.provider_online = true;
    const stripHtml = run(COwn, `colabDriveSetupStrip(${JSON.stringify(partialOnly)})`);
    has(stripHtml, "复制给 AI 自动处理", "未就绪提示条主按钮应为「复制给 AI 自动处理」");
    has(stripHtml, "不用 AI，手动命令", "未就绪提示条手动命令应锁进折叠框");
    has(stripHtml, 'data-help="colab_auto_sync"');
    ok(stripHtml.indexOf("复制给 AI 自动处理") < stripHtml.indexOf("不用 AI，手动命令"));
    // 2b. s3SyncOnly（目录共享已就绪，仅缺完整同步授权）：提示条与池主 4 步清单第 3 步手动折叠区均须给纯 Python drive-login + drive-setup + host install 完整步骤与首次授权提示
    const syncOnlyPool = {
      ...structuredClone(ovSnap.colab_pools[0]),
      is_owner: true, provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      supply_alert: null, rescue_count: 0, shared: false, members: ["boss"],
      job_counts: {queued: 0, running: 0, stopping: 0, done: 0, failed: 0, verify: 0},
      active_leases: 0, cu_summary: {total_cu: 0, by_user: {}, rows: []},
      drive_share_protocol: 1, drive_share_ready: true, drive_scope_level: "app_only", drive_setup_code: "ready",
      sync_protocol: 1, drive_sync_ready: false,
      provider_info: {
        online: true, reconciled: true, configured: true, last_seen: ovSnap.generated - 10,
        guard_version: 1, sessions_complete: true,
        drive_share_protocol: 1, drive_share_ready: true, drive_scope_level: "app_only", drive_setup_code: "ready",
        sync_protocol: 1, drive_sync_ready: false,
      },
    };
    const syncStripHtml = run(COwn, `colabDriveSetupStrip(${JSON.stringify(syncOnlyPool)})`);
    const syncListHtml = run(COwn, `colabOwnerChecklistSec(${JSON.stringify(syncOnlyPool)}, [], ${ovSnap.generated})`);
    for (const [label, html] of [["colabDriveSetupStrip(s3SyncOnly)", syncStripHtml], ["colabOwnerChecklistSec(s3SyncOnly)", syncListHtml]]) {
      has(html, "labmon colab drive-login", `${label} 手动折叠区须包含纯 Python drive-login 登录步骤`);
      has(html, "labmon colab drive-setup --pool colab:boss --json", `${label} 手动折叠区须包含 drive-setup 复查步骤`);
      has(html, "labmon colab host install --pool colab:boss", `${label} 手动折叠区须包含守护重启步骤`);
      has(html, "高级 → 转至应用（不安全）→ 继续", `${label} 须包含首次未验证应用警告一句引导`);
    }
    // 团队 OAuth 抽屉共用两种管理入口，普通成员不可直达。
    const oauthData = {configured: true, client_id_masked: "104517…nt.com", app_name: "LabMon Drive", can_manage: true};
    let offlineOauthFetches = 0;
    const COauthOffline = mkCtx(ovSrc, structuredClone(ovSnap), {
      hash: "#/colab", filename: "overview.js", protocol: "file:",
      fetch: async (u) => { if (String(u).includes("drive-oauth-client")) offlineOauthFetches += 1; return {ok: false, status: 404, json: async () => ({})}; },
      me: {name: "boss", role: "admin", write: true, entry: "lan", account: true},
    });
    const hOfflineBar = run(COauthOffline, "colabDriveOauthAdminBar()");
    await new Promise(r => setTimeout(r, 10));
    has(hOfflineBar, 'data-colab-oauth-admin="1"');
    has(hOfflineBar, 'data-configured="0"');
    has(hOfflineBar, "配置 OAuth 客户端");
    has(hOfflineBar, "配置桌面应用 OAuth Client ID 后，成员即可直接运行 <code>labmon colab drive-login</code>");
    ok(!hOfflineBar.includes("全组零配置直接运行"), "未配置引导须去除 AI 味宣传文案");
    ok(run(COauthOffline, "colabDriveOauthTopBtn()") === "", "未配置时顶栏不重复展示 Drive 设置按钮");
    ok(!hOfflineBar.includes("HTTP 404"), "离线态绝不可裸露 HTTP 404");
    has(hOfflineBar, 'class="btn mini-btn pri" data-drw="#/colab/drive-oauth"');
    ok(offlineOauthFetches === 0, "离线态 (!LIVE) 绝不发起 /api/colab/drive-oauth-client 请求");

    const COauth404 = mkCtx(ovSrc, structuredClone(ovSnap), {
      hash: "#/colab", filename: "overview.js", protocol: "http:",
      fetch: async () => ({ok: false, status: 404, json: async () => ({})}),
      me: {name: "boss", role: "admin", write: true, entry: "lan", account: true},
    });
    await run(COauth404, "colabDriveOauthLoad(true)");
    const h404Bar = run(COauth404, "colabDriveOauthAdminBar()");
    has(h404Bar, 'data-configured="0"');
    ok(!h404Bar.includes("HTTP 404") && run(COauth404, "COLAB_OAUTH.err") === null, "接口返回 404 时静默退回只读未配置态，绝不裸吐 HTTP 404");

    let adminOauthCur = structuredClone(oauthData), oauthBody;
    const COauthAdmin = mkCtx(ovSrc, structuredClone(ovSnap), {
      hash: "#/colab", filename: "overview.js",
      fetch: async (u, init) => {
        const url = String(u || "");
        const m = String(init?.method || "GET").toUpperCase();
        if (url.includes("api/colab/drive-oauth-client")) {
          if (m === "DELETE") {
            adminOauthCur = {configured: false, can_manage: true};
            return {ok: true, status: 200, json: async () => ({ok: true, ...adminOauthCur})};
          }
          if (m === "POST") {
            oauthBody = JSON.parse(init.body);
            adminOauthCur = structuredClone(oauthData);
            return {ok: true, status: 200, json: async () => ({ok: true, ...adminOauthCur})};
          }
          return {ok: true, status: 200, json: async () => adminOauthCur};
        }
        return {ok: true, status: 200, json: async () => ({ok: true, pools: ovSnap.colab_pools || [], invitations: []})};
      },
      me: {...ADMIN_ME, name: "boss", role: "admin", admin: true, write: true, entry: "lan", account: true},
    });
    COauthAdmin.RR = RR;
    await run(COauthAdmin, "colabDriveOauthLoad(true)");
    // 已配置默认收起态：页面顶部零大卡片常驻，收纳到顶栏右上角「立即采集」旁的二级按钮
    ok(run(COauthAdmin, "colabDriveOauthAdminBar()") === "", "已配置默认收起态不得在页面顶部常驻展示卡片");
    const hAdminPage = page(COauthAdmin, "#/colab");
    ok(!hAdminPage.includes('data-colab-oauth-admin="1"'), "已配置默认收起态 #/colab 主体顶部无常驻 OAuth 卡片");
    const hAdminTop = el(COauthAdmin, "top").innerHTML;
    has(hAdminTop, 'data-colab-oauth-btn="1"');
    has(hAdminTop, ">Drive 设置</span>");
    has(hAdminTop, "data-now");
    has(hAdminTop, 'class="btn" data-colab-oauth-btn="1" data-drw="#/colab/drive-oauth"');
    ok(hAdminTop.indexOf('data-colab-oauth-btn="1"') < hAdminTop.indexOf("data-now"), "Drive 设置按钮须位于顶栏右侧立即采集按钮旁边");
    ok(!hAdminTop.includes("client_secret"), "顶栏按钮不得出现任何 secret 字段");

    const oauthPane = () => el(COauthAdmin, "drwp").innerHTML;
    const openOauth = () => run(COauthAdmin, 'nav("#/colab/drive-oauth")');
    const oauthAct = (act, data = {}) => run(COauthAdmin, `colabPoolAct("oauth-${act}", ${JSON.stringify(data)})`);
    const oauthInput = (coauth, value) => ctx.fire(COauthAdmin, "input", {dataset: {coauth}, value});
    openOauth();
    const hAdminOpen = oauthPane();
    for (const part of ["data-dclose", "已配置", "104517…nt.com", "LabMon Drive", "清除 OAuth 配置", 'class="seg form-seg"',
      "JSON 导入", "手动填写", "从文件导入…", 'data-coauth-file="1"', 'data-coauth="raw_json"', 'data-coauth="app_name"',
      '<details class="dfold"><summary>如何获取 Google Cloud 桌面应用 JSON？', "发布应用（Publish app）", "高级 → 转至应用（不安全）→ 继续"]) has(hAdminOpen, part);
    ok(!hAdminOpen.includes("收起") && !el(COauthAdmin, "view").innerHTML.includes("data-colab-oauth-form"), "主页面不得内联表单");
    ok(hAdminOpen.indexOf("保存配置") > 0 && hAdminOpen.indexOf("保存配置") < hAdminOpen.indexOf("<details") &&
      hAdminOpen.indexOf("</details>") < hAdminOpen.indexOf("清除 OAuth 配置"), "保存后依次是折叠指引和危险区");
    await oauthAct("mode", {mode: "manual"});
    has(oauthPane(), 'data-coauth="client_id"');
    has(oauthPane(), 'type="password"');
    ok(!oauthPane().includes("raw_json"), "手动模式隐藏 JSON 输入");
    await oauthAct("save");
    has(oauthPane(), "请同时填写");
    oauthInput("client_id", "demo");
    oauthInput("client_secret", "sample");
    oauthInput("app_name", "应用");
    await oauthAct("save");
    ok(oauthBody.client_secret === "sample" && oauthBody.app_name === "应用" && !("raw_json" in oauthBody), "手动保存仅提交当前字段");
    ok(run(COauthAdmin, '!DKEY && !COLAB_OAUTH.clientSecret && location.hash === "#/colab"'), "手动保存后关闭并清空密钥");
    openOauth();
    await oauthAct("clear");
    has(oauthPane(), "确认清除", "首次点击在抽屉原地确认");
    ok(adminOauthCur.configured, "未确认不得清除");
    await oauthAct("clear", {cpYes: "1"});
    ok(!run(COauthAdmin, "DKEY || colabDriveOauthTopBtn()"), "清除后关闭抽屉并撤除顶栏入口");
    has(el(COauthAdmin, "view").innerHTML, 'data-configured="0"');
    openOauth();
    ok(!oauthPane().includes("oauth-clear") && !oauthPane().includes("coauth-summary"), "未配置无清除动作与摘要");
    const dropTarget = Object.assign(el(COauthAdmin, "coauth-json"), {
      tagName: "TEXTAREA", dataset: {coauth: "raw_json"},
      closest(selector) { return selector.includes("textarea") ? this : null; },
    });
    const dropFile = file => ctx.fire(COauthAdmin, "drop", dropTarget, {dataTransfer: {types: ["Files"], files: [file]}});
    has(oauthPane(), 'id="coauth-error"');
    COauthAdmin.FileReader = class { readAsText(file) { this.result = file.content; this.onload(); } };
    const content = JSON.stringify({installed: {client_id: "demo", client_secret: "sample"}});
    const checkFocusedImport = async (load, source) => {
      const doc = COauthAdmin.document;
      doc.activeElement = dropTarget;
      dropTarget.value = "旧内容";
      ctx.fire(COauthAdmin, "input", dropTarget);
      ok(run(COauthAdmin, "selecting()"), "文本框聚焦时阻止整页刷新");
      const alert = el(COauthAdmin, "coauth-error");
      dropFile({size: 65537});
      ok(!alert.hidden && alert.textContent.includes("64 KiB") && dropTarget.value === "旧内容", "超限时立即提示并保留原文");
      load();
      ok(dropTarget.value === content && doc.activeElement === dropTarget, source + "后聚焦框立即显示新 JSON");
      ok(run(COauthAdmin, "COLAB_OAUTH.rawJson") === content, source + "同步草稿");
      ok(alert.hidden && !alert.textContent, "导入成功清除旧错误");
      dropTarget.value = dropTarget.value.replace("demo", "demo2");
      ctx.fire(COauthAdmin, "input", dropTarget);
      const edited = content.replace("demo", "demo2");
      ok(run(COauthAdmin, "COLAB_OAUTH.rawJson") === edited, "继续编辑以导入内容为准");
      doc.activeElement = doc.body;
      oauthBody = null;
      await oauthAct("save");
      ok(oauthBody.raw_json === edited && !("client_secret" in oauthBody), source + "后保存编辑过的 JSON");
    };
    await checkFocusedImport(() => dropFile({size: content.length, content}), "拖入文件");
    ok(run(COauthAdmin, "!DKEY && !COLAB_OAUTH.rawJson && !colabDriveOauthAdminBar()"), "保存成功自动关闭并撤掉提示条");
    has(el(COauthAdmin, "top").innerHTML, 'data-colab-oauth-btn="1"');
    openOauth();
    has(oauthPane(), "104517…nt.com");
    const pick = () => ctx.fire(COauthAdmin, "change", {dataset: {coauthFile: "1"}, files: [{content, size: content.length}]});
    await checkFocusedImport(pick, "选择文件");
    openOauth();
    let finishRead;
    COauthAdmin.FileReader = class { readAsText(file) { this.result = file.content; finishRead = () => this.onload(); } };
    pick();
    ctx.fire(COauthAdmin, "keydown", el(COauthAdmin, "drwp"), {key: "Escape"});
    finishRead();
    ok(run(COauthAdmin, "!DKEY && !COLAB_OAUTH.rawJson"), "Esc 清理草稿，关闭后读完文件也不能回填");

    // 普通成员：无论已配置或未配置，顶栏与页面顶部均零入口
    const COauthUser = mkCtx(ovSrc, structuredClone(ovSnap), {hash: "#/colab", filename: "overview.js", me: {name: "amy", role: "user", write: true, entry: "lan", account: true}});
    COauthUser.RR = RR;
    run(COauthUser, `COLAB_OAUTH.data = ${JSON.stringify(oauthData)}; COLAB_OAUTH.loaded = true;`);
    ok(run(COauthUser, "colabDriveOauthAdminBar()") === "" && run(COauthUser, "colabDriveOauthTopBtn()") === "", "普通成员绝不渲染团队 OAuth 管理栏或顶栏按钮");
    const hUserPage = page(COauthUser, "#/colab");
    run(COauthUser, 'nav("#/colab/drive-oauth")');
    ok(run(COauthUser, '!DKEY && !route().drw && location.hash === "#/colab"'), "普通成员直达抽屉回退到 Colab 页");
    ok(!hUserPage.includes("data-colab-oauth-admin") && !el(COauthUser, "top").innerHTML.includes("data-colab-oauth-btn"), "普通成员 #/colab 整页与顶栏均无任何 OAuth 配置入口");

    // 3. 非池主成员视图隔离：隐藏「打开 Drive 回收站 / 复制清空命令」与池主总配额，池主保留
    const trashPoolBase = {
      ...structuredClone(ovSnap.colab_pools[0]),
      drive_summary: {at: ovSnap.generated - 30, shared: 1024 ** 3, trash: 2 * 1024 ** 3, by_user: {boss: {bytes: 2 * 1024 ** 3, in_pool: true}, zoe: {bytes: 1024 ** 3, in_pool: true}}},
      drive: {total_gb: 15, used_gb: 13.5, trash_gb: 2.0, free_gb: 1.5, updated_at: ovSnap.generated - 30},
      drive_storage: undefined,
    };
    const ownerDriveHtml = run(COwn, `driveOwnerCard(${JSON.stringify({...trashPoolBase, is_owner: true})})`);
    const memberDriveHtml = run(COwn, `driveSharedCard(${JSON.stringify({...trashPoolBase, is_owner: false, drive_storage: {space_low: true, projects: [], shared_dirs: []}})})`);
    has(ownerDriveHtml, "打开 Drive 回收站 ↗");
    has(ownerDriveHtml, "复制清空命令");
    ok(!memberDriveHtml.includes("打开 Drive 回收站") && !memberDriveHtml.includes("复制清空命令"),
      "非池主成员视角必须隐藏「打开 Drive 回收站 / 复制清空命令」写操作按钮");
    has(memberDriveHtml, "空间紧张");

    // 4. 分角色实时上手清单（#1229 + #1245 双选项卡 → 点开放大展开同源分步骤实时打勾清单）：
    // 4a. 零池空态且已有待接受邀请（invCnt > 0）：顶部展示邀请卡，下方双选项卡默认保持紧凑收起，点开 member 不重复出填邮箱框
    const zeroSnap = {
      ...structuredClone(ovSnap),
      hosts: [], projects: [], pool: null, fleet: null,
      colab_pools: [], my_colab: null, colab_invitation_count: 1,
      _colab_invitations: [{invite_id: "inv-z1", pool_id: "colab:boss", label: "Boss 共享池", invited_at: ovSnap.generated - 60, status: "pending"}],
    };
    const CZero = mkCtx(ovSrc, structuredClone(zeroSnap), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [], invitations: zeroSnap._colab_invitations})};
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: null, revision: 0})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: newUserMe});
    CZero.RR = RR;
    page(CZero, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const hZero = el(CZero, "view").innerHTML;
    clean(hZero, "#1245 零池空态（有待接受邀请）默认收起双选卡");
    has(hZero, 'data-colab-empty-guide="1"');
    has(hZero, 'data-help="colab_overview"');
    has(hZero, 'data-help="colab_invite_drive"');
    has(hZero, 'data-colab-role="member"');
    has(hZero, 'data-colab-role="owner"');
    has(hZero, "用别人共享的 Colab");
    has(hZero, "接入自己的 Colab");
    has(hZero, "本机不用安装任何工具");
    has(hZero, "待接受的 Colab 池邀请");
    has(hZero, "有 1 份邀请待接受");
    ok(!hZero.includes('data-colab-guide-panel='), "存在待接受邀请时下方双选项卡默认保持收起，不与顶部邀请卡抢焦点");
    ok(!hZero.includes("去填 Google 邮箱") && !hZero.includes("SSH 私钥") && !hZero.includes("先改池设置"),
      "零池分流卡不得出现硬跳 #/me 的去填邮箱按钮、无关 SSH 声明或多余设置按钮");
    // 手动点开「用别人共享的 Colab」：因 invCnt > 0 且未绑邮箱，不重复渲染就地填邮箱输入框，而是引导点上方「接受邀请」一步完成
    run(CZero, 'colabPoolAct("guide-role", {role: "member"})');
    const hZeroMem = el(CZero, "view").innerHTML;
    clean(hZeroMem, "#1245 有待接受邀请时展开成员步骤");
    has(hZeroMem, 'data-colab-guide-panel="member"');
    has(hZeroMem, "点上方「接受邀请」填入 Google 邮箱即可一步完成绑定并加入");
    has(hZeroMem, "去上方接受邀请 ↑");
    ok(!hZeroMem.includes('data-colab-ge-in='), "已有待接受邀请且未绑邮箱时，点开成员步骤不得重复渲染就地填邮箱输入框");
    // 切换点开「接入自己的 Colab」：展开 4 步同源清单 + 两个水平对齐的折叠项（manualFold 不附带 .colab-manual-fold）
    run(CZero, 'colabPoolAct("guide-role", {role: "owner"})');
    const hZeroOwn = el(CZero, "view").innerHTML;
    clean(hZeroOwn, "#1245 零池展开池主 4 步清单");
    has(hZeroOwn, 'data-colab-guide-panel="owner"');
    has(hZeroOwn, ">0 / 4<");
    has(hZeroOwn, "启用个人 Colab 池");
    has(hZeroOwn, "接通本机供给端");
    has(hZeroOwn, "云盘共享与自动同步就绪");
    has(hZeroOwn, "跑第一条实验或邀队友");
    has(hZeroOwn, "复制给 AI 自动接入");
    has(hZeroOwn, "预览指令");
    has(hZeroOwn, "不用 AI，手动命令");
    ok(/<\/div>\s*<div class="colab-ob-acts">[\s\S]*?<\/div>\s*<div class="colab-ob-extra">/.test(hZeroOwn),
      ".colab-ob-extra 必须提升为 .colab-ob-step 直接子元素以跨满步骤内容全宽");
    ok(!/class="[^"]*colab-manual-fold[^"]*colab-lite-fold|class="[^"]*colab-lite-fold[^"]*colab-manual-fold/.test(hZeroOwn),
      "同排折叠项 manualFold 不得同时附带 colab-manual-fold 与 colab-lite-fold 导致上下错位");
    // 再次点 owner 收起面板
    run(CZero, 'colabPoolAct("guide-role", {role: "owner"})');
    ok(!el(CZero, "view").innerHTML.includes('data-colab-guide-panel='), "再次点击已展开选项卡应平滑收起");

    // 4a-2. 无邀请空壳个人池（normal --as empty 真实形态，invCnt === 0）：默认对称双选卡，点开 member 就地填写/修改 Google 邮箱（POST /api/account/google-email）
    const shellSnap = {
      ...structuredClone(zeroSnap),
      colab_invitation_count: 0,
      _colab_invitations: [],
      colab_pools: [{
        pool_id: "colab:carol", owner: "carol", label: "carol 的 Colab 池",
        members: ["carol"], member_weights: {carol: 1.0}, member_cu_7d: {carol: 0.0},
        shared: false, is_owner: true, concurrency_mode: "auto", max_concurrent: 5, effective_cap: 5,
        gpu_order: [], high_mem: false, default_timeout_min: 360, default_max_cu: null, idle_release_s: 3600,
        require_drive_sync: null, effective_require_drive_sync: false,
        job_counts: {queued: 0, running: 0, stopping: 0, done: 0, failed: 0, verify: 0},
        active_leases: 0, warm_cards_count: 0, warm_cards: [], manual_online: [], adoptable_sessions: [],
        waiting: [], waiting_total: 0, balance: null, rate: null, active: null, updated: null,
        cu_summary: {total_cu: 0, by_user: {}, rows: []}, lots: [], subscription: null, expire_at: null,
        provider_online: false, provider_status: "stale", provider_frozen: false, lease_frozen: false,
        drive_share_protocol: 0, drive_setup_code: "upgrade_required", drive_share_ready: false,
        provider_info: {online: false, reconciled: false, last_seen: null, configured: false, drive_share_protocol: 0},
        grab_progress: {active: false, tasks: []}, grab_attention: null,
      }],
    };
    const carolMe = {...newUserMe, name: "carol"};
    let carolGe = null;
    const geCalls = [];
    const CShell = mkCtx(ovSrc, structuredClone(shellSnap), {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(shellSnap)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(shellSnap.colab_pools), invitations: []})};
      if (u === "api/account/google-email" && o?.method === "POST") {
        const body = JSON.parse(o.body || "{}");
        geCalls.push(body);
        carolGe = body.google_email || null;
        return {ok: true, status: 200, json: async () => ({ok: true, google_email: carolGe, revision: 1, affected_pools: 0})};
      }
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: carolGe, revision: carolGe ? 1 : 0})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: carolMe});
    CShell.RR = RR;
    page(CShell, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const hShell = el(CShell, "view").innerHTML;
    clean(hShell, "#1245 预建未激活空壳个人池双路径选项卡");
    has(hShell, 'data-colab-empty-guide="1"', "仅含未激活空壳个人池时必须展示双路径引导卡");
    has(hShell, 'data-colab-role="member"');
    has(hShell, 'data-colab-role="owner"');
    has(hShell, "用别人共享的 Colab");
    has(hShell, "接入自己的 Colab");
    ok(!hShell.includes("去填 Google 邮箱") && !hShell.includes("待升级供给端") && !hShell.includes('class="card pool-card colab-pool-card"') && !hShell.includes("先改池设置") && !hShell.includes("SSH 私钥"),
      "未激活空壳个人池不得展示硬跳去填邮箱链接、空壳池卡、多余设置按钮或无关 SSH 声明");
    // 点开「用别人共享的 Colab」：未绑邮箱时步骤 1 渲染就地内联输入框 + 「保存邮箱」主按钮
    run(CShell, 'colabPoolAct("guide-role", {role: "member"})');
    const hShellMem = el(CShell, "view").innerHTML;
    clean(hShellMem, "#1245 无邀请展开成员 3 步（未绑邮箱）");
    has(hShellMem, 'data-colab-guide-panel="member"');
    has(hShellMem, ">0 / 3<");
    has(hShellMem, 'data-colab-ge-in="guide"', "未绑邮箱时步骤 1 应渲染就地内联 Google 邮箱输入框");
    has(hShellMem, 'data-cp-act="ge-save"', "未绑邮箱时应提供就地保存邮箱主按钮");
    has(hShellMem, "保存邮箱");
    ok(!hShellMem.includes('href="#/me"'), "成员步骤 1 就地填邮箱不得出现硬跳 #/me 的链接");
    // 空输入提交：拦截不发请求并显示校验提示
    await run(CShell, 'colabGuideEmailSave("guide")');
    ok(geCalls.length === 0, "空邮箱提交不应发 POST api/account/google-email");
    has(el(CShell, "view").innerHTML, "请填写有效的 Google 邮箱");
    // 填写合法邮箱并提交：复用唯一 POST api/account/google-email，同步 ACC.googleEmail 并立刻打绿勾 ✓
    run(CShell, 'colabGuideEmailInput({dataset: {colabGeIn: "guide"}, value: "carol@example.test"})');
    await run(CShell, 'colabGuideEmailSave("guide")');
    await new Promise(r => setTimeout(r, 20));
    ok(geCalls.length === 1 && geCalls[0].google_email === "carol@example.test", "就地保存必须调用 POST api/account/google-email");
    ok(run(CShell, 'ACC.googleEmail?.google_email === "carol@example.test" && accGoogleEmail() === "carol@example.test"'),
      "就地保存后必须同步 ACC.googleEmail 状态与 accGoogleEmail()");
    const hShellBound = el(CShell, "view").innerHTML;
    clean(hShellBound, "#1245 就地保存邮箱后实时打绿勾");
    has(hShellBound, ">1 / 3<", "保存邮箱后步骤 1 应立即打绿勾 ✓");
    has(hShellBound, 'data-colab-ge-state="bound"');
    has(hShellBound, "已绑定");
    has(hShellBound, "carol@example.test");
    has(hShellBound, 'data-cp-act="ge-edit"', "已绑定态应提供就地「修改」次按钮");
    ok(!hShellBound.includes("去填 Google 邮箱"), "已绑定态不得出现去填 Google 邮箱链接");
    // 点击「修改」展开编辑态，再点「取消」恢复已绑定微标
    run(CShell, 'colabPoolAct("ge-edit", {geKey: "guide"})');
    const hShellEdit = el(CShell, "view").innerHTML;
    has(hShellEdit, 'data-colab-ge-state="edit"');
    has(hShellEdit, 'data-cp-act="ge-cancel"', "修改态应提供取消按钮");
    run(CShell, 'colabPoolAct("ge-cancel", {geKey: "guide"})');
    has(el(CShell, "view").innerHTML, 'data-colab-ge-state="bound"', "取消修改后应回到已绑定微标态");
    // 切换展开池主 4 步：已预建空壳池步骤 1 打勾（进度 1 / 4）且含预览指令与手动命令
    run(CShell, 'colabPoolAct("guide-role", {role: "owner"})');
    const hShellOwn = el(CShell, "view").innerHTML;
    has(hShellOwn, 'data-colab-guide-panel="owner"');
    has(hShellOwn, ">1 / 4<", "存在后端预建空壳个人池时步骤 1 应如实标为已完成");
    has(hShellOwn, "复制给 AI 自动接入");
    has(hShellOwn, "预览指令");
    has(hShellOwn, "不用 AI，手动命令");
    // 池主仅发出待确认邀请（尚未接通供给端、无任务无余额）时，由后端投影 pending_invites_count 保持可用，正常展示池卡与设置撤回入口
    run(CShell, 'D.colab_pools[0].pending_invites_count = 1; render(false);');
    ok(run(CShell, 'colabPoolIsUsable(D.colab_pools[0])') === true, "仅含 pending_invites_count > 0 的个人池必须判定为可用");
    const hPendingInv = el(CShell, "view").innerHTML;
    has(hPendingInv, 'class="card pool-card colab-pool-card"', "有待确认发出邀请时必须保留完整池卡与设置入口");
    has(hPendingInv, 'data-drw="#/colab/edit/colab%3Acarol/members"', "有待确认发出邀请时必须可直达池成员与邀请区撤回邀请");
    ok(!hPendingInv.includes('data-colab-empty-guide="1"'), "有待确认发出邀请时不得跌回空态双角色分流卡");
    // 撤回邀请（pending_invites_count 归 0）后回到空态双角色分流卡
    run(CShell, 'D.colab_pools[0].pending_invites_count = 0; render(false);');
    ok(run(CShell, 'colabPoolIsUsable(D.colab_pools[0])') === false, "撤回待确认邀请且无其他激活痕迹时应回到空壳判定");
    has(el(CShell, "view").innerHTML, 'data-colab-empty-guide="1"', "撤回待确认邀请后应回到空态双角色分流卡");
    // 池主保存任意非默认并发/保护策略（或后端标记 has_custom_config）时，即使尚未接通供给端，也必须保留完整池卡与设置入口
    for (const [desc, patch] of [
      ["max_concurrent=1", {max_concurrent: 1}],
      ["default_timeout_min=60", {default_timeout_min: 60}],
      ["idle_release_s=0", {idle_release_s: 0}],
      ["require_drive_sync=false", {require_drive_sync: false}],
      ["has_custom_config=true", {has_custom_config: true}],
    ]) {
      const pCustom = {...structuredClone(shellSnap.colab_pools[0]), ...patch};
      ok(run(CShell, `colabPoolIsUsable(${JSON.stringify(pCustom)})`) === true, `保存 ${desc} 后 colabPoolIsUsable 必须为 true`);
    }
    run(CShell, 'D.colab_pools[0].max_concurrent = 1; D.colab_pools[0].has_custom_config = true; render(false);');
    has(el(CShell, "view").innerHTML, 'class="card pool-card colab-pool-card"', "保存自定义并发上限后必须展示池卡而非退回空态分流卡");
    has(el(CShell, "view").innerHTML, 'data-drw="#/colab/edit/colab%3Acarol/members"', "保存自定义并发上限后必须保留池主操作入口");
    run(CShell, 'D.colab_pools[0].max_concurrent = 5; D.colab_pools[0].has_custom_config = false; render(false);');
    // 一旦接通供给端、开启共享或产生任务/余额，即自动切入完整池卡（含池主上手清单）
    run(CShell, 'D.colab_pools[0].provider_online = true; D.colab_pools[0].provider_info.configured = true; render(false);');
    const hActivated = el(CShell, "view").innerHTML;
    has(hActivated, 'class="card pool-card colab-pool-card"', "接通供给端后必须自动切入完整池卡");
    ok(!hActivated.includes('data-colab-empty-guide="1"'), "激活后应退出空态双角色分流卡");

    // 4a-2b. 离线静态预览态（!LIVE）：点开选项卡正常展开，未绑邮箱时就地表单友好禁用并提示只读，已绑邮箱时展示已绑定微标且修改按钮禁用
    const offSnap = structuredClone(shellSnap);
    delete offSnap._google_email;
    const COffline = mkCtx(ovSrc, offSnap, {hash: "#/colab", filename: "overview.js", protocol: "file:"});
    COffline.RR = RR;
    page(COffline, "#/colab");
    run(COffline, 'colabPoolAct("guide-role", {role: "member"})');
    const hOffMem = el(COffline, "view").innerHTML;
    clean(hOffMem, "#1245 离线只读态展开成员步骤");
    has(hOffMem, 'data-colab-ge-in="guide"');
    has(hOffMem, "离线预览为只读");
    const offSaved = await run(COffline, 'colabGuideEmailSave("guide")');
    ok(offSaved === false, "离线只读态调用 colabGuideEmailSave 应友好返回 false");
    run(COffline, 'D._google_email = "carol@example.test"; render(false);');
    const hOffBound = el(COffline, "view").innerHTML;
    has(hOffBound, 'data-colab-ge-state="bound"', "离线快照带 _google_email 时应展示已绑定微标");
    has(hOffBound, "carol@example.test");

    // 4a-3. 去黑话回归：面向用户文案剥离裸 HTTP 状态码（412/429/400）与内部档位键 :hm/:std
    const friendly412 = run(COwn, 'colabFriendlyErr("档位 A100:hm 满卡/无余量（412），冷却后顺延/重试")');
    ok(!friendly412.includes("412") && !friendly412.includes(":hm") && friendly412.includes("A100 高内存") && friendly412.includes("暂时满卡"),
      "面向用户的抢卡说明不得透出裸 412 状态码或 :hm 内部键：" + friendly412);
    const colabMain = page(mkCtx(ovSrc, structuredClone(J("overview_colab.json")), {hash: "#/colab", filename: "overview.js", me: bossMe}), "#/colab");
    ok(!colabMain.includes("（412）") && !colabMain.includes("(412)") && !colabMain.includes("A100:hm"),
      "主卡抢卡进度区与冷却行不得展示裸 412 或 A100:hm");

    // 4b. 新入池成员上手清单（含全站仅需一次的本机 Drive 授权步、SVG 示意图与防重复收起）
    const newMemPool = {
      ...structuredClone(ovSnap.colab_pools[2]),
      pool_id: "colab:carol", is_owner: false, members: ["carol", "zoe"],
      member_stats: [{user: "carol", role: "owner", cu_total: 10, running: 0, queued: 0}, {user: "zoe", role: "member", cu_total: 0, running: 0, queued: 0}],
      cu_summary: {total_cu: 10, by_user: {carol: 10}, rows: []},
      waiting: [], warm_cards: [],
      my_drive: {state: "shared", folder_id: "fld-zoe-1", webViewLink: "https://drive.google.com/drive/folders/fld-zoe-1"},
    };
    const newMemPool2 = {
      ...structuredClone(newMemPool),
      pool_id: "colab:dave", label: "Dave 的池", members: ["dave", "zoe"],
      member_stats: [{user: "dave", role: "owner", cu_total: 5, running: 0, queued: 0}, {user: "zoe", role: "member", cu_total: 0, running: 0, queued: 0}],
      my_drive: {state: "shared", folder_id: "fld-zoe-2", webViewLink: "https://drive.google.com/drive/folders/fld-zoe-2"},
    };
    const memAuthPosts = [];
    const memSnap = {...structuredClone(zeroSnap), colab_pools: [newMemPool], colab_invitation_count: 0, _colab_invitations: []};
    const CMemNew = mkCtx(ovSrc, structuredClone(memSnap), {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(memSnap)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [newMemPool], invitations: []})};
      if (u === "api/colab/drive-oauth-client") return {ok: true, status: 200, json: async () => ({configured: true, app_name: "LabDrive Demo", client_id_masked: "123456…789012", can_manage: false})};
      if (u === "api/account/drive-auth" && o?.method === "POST") {
        const body = JSON.parse(o.body || "{}");
        memAuthPosts.push(body);
        return {ok: true, status: 200, json: async () => ({ok: true, drive_auth_at: body.authorized ? 1735000000.5 : null})};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: {...newUserMe, drive_auth_at: null}});
    CMemNew.RR = RR;
    page(CMemNew, "#/colab");
    await run(CMemNew, "colabDriveOauthLoad(true)");
    await new Promise(r => setTimeout(r, 30));
    const hMemNew = el(CMemNew, "view").innerHTML;
    clean(hMemNew, "#1229 新入池成员 4 步清单");
    has(hMemNew, 'data-colab-checklist="member"');
    has(hMemNew, "成员上手进度");
    has(hMemNew, "进度 2 / 4");
    has(hMemNew, "确认 Google 邮箱入池");
    has(hMemNew, "个人共享目录就绪");
    has(hMemNew, "完成本机 Google Drive 首次授权（全站仅需一次）");
    has(hMemNew, 'data-colab-drive-auth-guide="1"');
    has(hMemNew, "LabDrive Demo");
    has(hMemNew, "<svg class=\"colab-dauth-svg\"");
    has(hMemNew, "var(--card)");
    has(hMemNew, "var(--accent)");
    has(hMemNew, "var(--bad)");
    has(hMemNew, 'class="is-on-accent is-step"');
    has(hMemNew, 'class="is-on-accent is-btn"');
    has(hMemNew, 'class="is-on-fg is-step"');
    has(hMemNew, 'class="is-warn"');
    has(hMemNew, 'class="is-accent"');
    has(hMemNew, 'class="is-go"');
    has(hMemNew, 'data-cp-act="drive-auth-done"');
    has(hMemNew, "发给实验 AI 跑第一条实验");
    ok(run(CMemNew, "colabDriveOauthAdminBar()") === "" && run(CMemNew, "colabDriveOauthTopBtn()") === "",
      "普通成员读取脱敏应用名后绝不展示团队 OAuth 管理入口");
    // 英文态 SVG 引导零中文残留
    const hGuideEn = run(CMemNew, '(() => { const prev = ME; ME = {...ME, lang: "en", resolved_lang: "en"}; try { return colabDriveAuthGuideBox("LabDrive Demo"); } finally { ME = prev; } })()');
    has(hGuideEn, "Advanced");
    has(hGuideEn, "Go to LabDrive Demo (unsafe)");
    has(hGuideEn, "Continue");
    ok(!/[\u4e00-\u9fff]/.test(hGuideEn), "英文态授权引导与 2 步 SVG 示意图不得残留中文");
    // 点击「我已在本机完成」写入 drive_auth_at 并收起示意图与按钮
    await run(CMemNew, 'colabPoolAct("drive-auth-done")');
    ok(memAuthPosts.length === 1 && memAuthPosts[0].authorized === true && Object.keys(memAuthPosts[0]).length === 1,
      "我已在本机完成仅发送 {authorized: true}，绝不含凭据字段");
    const hMemAuthed = el(CMemNew, "view").innerHTML;
    has(hMemAuthed, "进度 3 / 4");
    ok(!hMemAuthed.includes('data-colab-drive-auth-guide="1"'), "授权完成后必须收起 2 步 SVG 示意图");
    ok(!hMemAuthed.includes('data-cp-act="drive-auth-done"'), "授权完成后必须收起「我已在本机完成」按钮");
    // 加入第 2 个共享池时，已授权成员不重复要求配授权
    run(CMemNew, `D.colab_pools = [${JSON.stringify(newMemPool2)}]; render(false);`);
    const hPool2 = el(CMemNew, "view").innerHTML;
    ok(!hPool2.includes('data-colab-drive-auth-guide="1"') && !hPool2.includes('data-colab-auth-copy='),
      "已授权成员加入第 2 个共享池绝不重复要求配授权");
    // 跑过首单后自动收起
    run(CMemNew, `D.colab_pools = [${JSON.stringify(newMemPool)}]; D.colab_pools[0].member_stats[1].cu_total = 1.2; render(false);`);
    const hMemDone = el(CMemNew, "view").innerHTML;
    ok(!hMemDone.includes('data-colab-checklist="member"'), "成员跑过首单后上手清单必须自动收起");
    has(hMemDone, 'data-colab-mydrive="colab:carol" data-share-state="shared"', "清单收起后已共享状态融入底部 Google Drive 行");
    ok(!hMemDone.includes('class="colab-mydrive-bar is-ok" data-colab-mydrive="colab:carol"'), "清单收起后顶部不再占高渲染大绿条");
    // 池主手动命令折叠区同样复用 colabDriveAuthGuideBox
    const hOwnerManual = run(CMemNew, 'colabDriveManualFold("colab:boss", {ready: false, syncProtocol: 1, autoSyncReady: false})');
    has(hOwnerManual, 'data-colab-drive-auth-guide="1"', "池主手动命令折叠区必须复用 colabDriveAuthGuideBox");

    // 4b-1b. PR #1529 R2 回归：停留在 #/colab 且尚未完成 Drive 授权时，mePushRefreshIfDue 复用 30 秒节流拉取 /api/me，同步 ME.drive_auth_at 后自动打勾收起引导示意图
    let pollMeCalls = 0;
    const pollMeAuthed = {...newUserMe, drive_auth_at: 1735000123.5};
    const CMemPoll = mkCtx(ovSrc, structuredClone(memSnap), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(memSnap)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [newMemPool], invitations: []})};
      if (u === "api/colab/drive-oauth-client") return {ok: true, status: 200, json: async () => ({configured: true, app_name: "LabDrive Demo", client_id_masked: "123456…789012", can_manage: false})};
      if (u === "api/me") {
        pollMeCalls += 1;
        return {ok: true, status: 200, json: async () => structuredClone(pollMeAuthed)};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: {...newUserMe, drive_auth_at: null}});
    CMemPoll.RR = RR;
    page(CMemPoll, "#/colab");
    has(el(CMemPoll, "view").innerHTML, 'data-colab-drive-auth-guide="1"');
    const pollNowMs = 1796000000000;
    run(CMemPoll, `ACC.load.me = false; ACC.at.me = ${pollNowMs - 10000};`);
    ok(run(CMemPoll, `mePushRefreshIfDue(${pollNowMs})`) === false && pollMeCalls === 0, "#/colab 未满 30 秒不应重复拉 /api/me");
    ok(run(CMemPoll, `mePushRefreshIfDue(${pollNowMs + 31000})`) === true, "#/colab 满 30 秒应触发 /api/me 刷新");
    await new Promise(r => setTimeout(r, 20));
    ok(pollMeCalls === 1, "#/colab 刷新应只请求 1 次 /api/me");
    ok(run(CMemPoll, "ME.drive_auth_at") === 1735000123.5, "刷新后应同步 ME.drive_auth_at");
    const hPollDone = el(CMemPoll, "view").innerHTML;
    has(hPollDone, "进度 3 / 4");
    ok(!hPollDone.includes('data-colab-drive-auth-guide="1"'), "同步到 drive_auth_at 后必须自动收起 2 步 SVG 示意图");
    ok(run(CMemPoll, `mePushRefreshIfDue(${pollNowMs + 90000})`) === false && pollMeCalls === 1, "授权完成后不再重复轮询 /api/me");

    // 4b-2. 池内已入池但缺邮箱（needs_email）：复用就地内联 Google 邮箱表单，直接 POST api/account/google-email，不硬跳 #/me
    const needEmailPool = {
      ...structuredClone(newMemPool),
      my_drive: {state: "needs_email", error_code: "needs_email", folder_id: null, webViewLink: null},
    };
    const memGePosts = [];
    const CMemNeedGe = mkCtx(ovSrc, {...structuredClone(memSnap), colab_pools: [needEmailPool]}, {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => ({...structuredClone(memSnap), colab_pools: [needEmailPool]})};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [needEmailPool], invitations: []})};
      if (u === "api/account/google-email" && o?.method === "POST") {
        const body = JSON.parse(o.body || "{}");
        memGePosts.push(body);
        return {ok: true, status: 200, json: async () => ({ok: true, google_email: body.google_email, revision: 2, affected_pools: 1})};
      }
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: memGePosts.at(-1)?.google_email || null, revision: memGePosts.length ? 2 : 0})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: newUserMe});
    CMemNeedGe.RR = RR;
    page(CMemNeedGe, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    const hMemNeed = el(CMemNeedGe, "view").innerHTML;
    clean(hMemNeed, "#1245 池内成员清单就地补填 Google 邮箱");
    has(hMemNeed, 'data-colab-checklist="member"');
    has(hMemNeed, 'data-colab-need-email="colab:carol"');
    has(hMemNeed, 'data-colab-ge-in="mem:colab:carol"');
    ok(!hMemNeed.includes("去填 Google 邮箱"), "池内缺邮箱步骤 1 不得再出现硬跳 #/me 的去填 Google 邮箱链接");
    run(CMemNeedGe, 'colabGuideEmailInput({dataset: {colabGeIn: "mem:colab:carol"}, value: "zoe@example.test"})');
    await run(CMemNeedGe, 'colabGuideEmailSave("mem:colab:carol")');
    ok(memGePosts.length === 1 && memGePosts[0].google_email === "zoe@example.test",
      "池内成员清单就地提交必须复用 POST api/account/google-email");

    // 5. 首页新用户首屏联动（homeOnboardCard 第 1 步）：
    // 5a. 仅有待确认 Colab 池邀请：不误报“你的账号还没有能用的主机”，给主按钮「前往 Colab 池」
    const hHomeInv = page(CZero, "#/");
    clean(hHomeInv, "#1229 首页待确认邀请联动");
    ok(!hHomeInv.includes("你的账号还没有能用的主机"), "有待确认 Colab 池邀请时绝不可误报没有能用的主机");
    has(hHomeInv, "待接受的 Colab 池邀请");
    has(hHomeInv, 'href="#/colab">前往 Colab 池</a>');

    // 5b. 已有可用共享 Colab 池：第 1 步「算力已分配」亮绿勾并给「前往 Colab 池」入口
    const hHomePool = page(CMemNew, "#/");
    clean(hHomePool, "#1229 首页可用 Colab 池联动");
    ok(!hHomePool.includes("你的账号还没有能用的主机"), "已有可用 Colab 池时绝不可误报没有能用的主机");
    has(hHomePool, "可用 Colab 池 1 个");
    has(hHomePool, 'href="#/colab">前往 Colab 池</a>');
    has(hHomePool, "进度 1 / 4", "仅有可用 Colab 池时步骤 1 应直接亮绿勾");

    // 5c. 仅含后端预建空壳未配置个人池时，不算可用算力（不误亮绿勾）
    ok(run(CMemNew, 'colabPoolIsUsable({pool_id: "colab:zoe", is_owner: true, provider_online: false, provider_info: {configured: false, last_seen: null}, balance: null, active_leases: 0, warm_cards_count: 0, shared: false})') === false,
      "未配置的空壳个人 Colab 池不得误判为已可用算力");
    ok(run(CMemNew, 'colabPoolIsUsable({pool_id: "colab:zoe", is_owner: true, provider_online: true})') === true,
      "供给端在线的个人池应判定为可用算力");

    // 6. 窄屏布局防空白 & 同排折叠项对齐：.colab-role-grid / .colab-role-card 严禁像素 flex-basis，且 .colab-role-links > details 统一 margin: 0
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCss, ".colab-dauth-svg text.is-on-accent { fill: #fff; }");
    has(ovCss, ".colab-dauth-svg text.is-on-fg { fill: var(--card); }");
    has(ovCss, ".colab-role-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; align-items: stretch; }");
    has(ovCss, ".colab-role-grid { grid-template-columns: minmax(0, 1fr); gap: 10px; }");
    has(ovCss, ".colab-ob-extra { grid-column: 2 / -1;");
    has(ovCss, ".colab-role-links > details { margin: 0; }");
    has(ovCss, ".colab-role-links > details[open] { flex: 1 0 100%; width: 100%; }");
    ok(ovCss.indexOf(".colab-manual-fold {") < ovCss.indexOf(".colab-lite-fold {"),
      ".colab-lite-fold 必须定义在 .colab-manual-fold 之后，防 margin-top 覆盖错位");
    ok(!/\.colab-role-(?:card|grid)\s*\{[^}]*flex:\s*\d+\s+\d+\s+\d+px/.test(ovCss),
      ".colab-role-card 与 .colab-role-grid 不得使用像素 flex-basis");
  });
  ta("overview", "#1254 Colab 机型与巡检：单端点非线性时间轴（15秒–60分）、指针拖拽、键盘微调、15秒保存与14秒拒收", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab.json")));
    snap._colab_host["colab:boss"].grab.settings = {interval_s: 30, default_wait_h: null};
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/colab/pools/colab:boss/host") return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host["colab:boss"])};
      if (u === "api/colab/pools/colab:boss/grab/settings") {
        snap._colab_host["colab:boss"].grab.settings = {interval_s: body.interval_s, default_wait_h: body.default_wait_h};
        return {ok: true, status: 200, json: async () => ({ok: true, settings: snap._colab_host["colab:boss"].grab.settings})};
      }
      if (u === "overview.json" || u.startsWith("overview.json?")) return {ok: true, status: 200, json: async () => structuredClone(snap)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    C.RR = RR;
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const h = el(C, "drwp").innerHTML;
    clean(h, "#1254 Colab 自动抢卡单端点时间轴抽屉");
    has(h, 'data-ax="colab-grab"', "应渲染共用单端点时间轴组件");
    has(h, "30 秒", "默认应显示 30 秒");
    has(h, "默认 30 秒，最低 15 秒（再低可能触发官方限流）", "应展示清晰限流提示");
    for (const lbl of ["15秒", "30秒", "1分", "5分", "15分", "60分"]) has(h, `>${lbl}<`, "应渲染非线性刻度：" + lbl);
    has(h, 'min="15" max="3600" step="1" data-cgrabf="interval_s" value="30"');
    ok(!h.includes('data-cgrabf="min_min"') && !h.includes('data-cgrabf="max_min"'), "不得残留旧双端点分钟输入框");

    // 模拟 Pointer 拖拽单端点到 1 分（2/5 宽度 = 240px），再测试 Escape 还原、键盘 Home 回到 15 秒与 PageUp 跳至 30 秒
    const dragRes = run(C, `(() => {
      const mkNode = (attrs = {}) => {
        const n = document.createElement("div");
        for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
        n.getBoundingClientRect = () => ({left: 0, top: 0, width: 600, height: 28, right: 600, bottom: 28});
        return n;
      };
      const root = mkNode({"data-ax": "colab-grab", "data-pid": "colab:boss"});
      const track = mkNode({"data-ax-track": ""});
      const fill = mkNode({"data-ax-fill": ""});
      const valEl = mkNode({"data-ax-val": ""});
      const tVal = mkNode({"data-ax-thumb": "val"});
      const map = {"[data-ax-track]": track, "[data-ax-fill]": fill, "[data-ax-val]": valEl, '[data-ax-thumb="val"]': tVal};
      root.querySelector = s => map[s] || null;
      tVal.closest = s => (s === "[data-ax]" ? root : s === "[data-ax-track]" ? track : s === "[data-ax-thumb]" ? tVal : null);
      track.closest = s => (s === "[data-ax]" ? root : s === "[data-ax-track]" ? track : null);
      const fireEv = (type, target, extra = {}) => {
        let stop = false;
        const ev = {type, target, pointerId: 1, button: 0, preventDefault() {}, stopImmediatePropagation() { stop = true; }, ...extra};
        for (const cap of [true, false]) for (const l of document.on[type] || []) if (l.cap === cap && !stop) l.fn(ev);
      };
      // 1) 拖单端点到 240px（2/5 -> 60s = 1 分钟）
      fireEv("pointerdown", tVal, {clientX: 120});
      const dragging = editing();
      fireEv("pointermove", tVal, {clientX: 240});
      fireEv("pointerup", tVal, {clientX: 240});
      const afterDrag = {...CGRAB.cfg, text: valEl.textContent};
      // 2) 拖到 480px（4/5 -> 900s = 15 分钟）后按 Escape 取消应还原为 60s
      fireEv("pointerdown", tVal, {clientX: 240});
      fireEv("pointermove", tVal, {clientX: 480});
      fireEv("keydown", tVal, {key: "Escape"});
      const afterEsc = {...CGRAB.cfg};
      // 3) 键盘按 Home 回到 15 秒
      fireEv("keydown", tVal, {key: "Home"});
      const afterHome = {...CGRAB.cfg, text: valEl.textContent};
      return {dragging, afterDrag, afterEsc, afterHome, idleAfter: editing()};
    })()`);
    ok(dragRes.dragging === true && dragRes.idleAfter === false, "拖拽期间 editing() 应置真防刷新，松手恢复");
    ok(dragRes.afterDrag.interval_s === "60" && dragRes.afterDrag.text === "1 分钟", "拖动单端点应同步状态与读数：" + JSON.stringify(dragRes.afterDrag));
    ok(dragRes.afterEsc.interval_s === "60", "Escape 取消应恢复原值：" + JSON.stringify(dragRes.afterEsc));
    ok(dragRes.afterHome.interval_s === "15" && dragRes.afterHome.text === "15 秒", "Home 键应跳至最低 15 秒：" + JSON.stringify(dragRes.afterHome));

    // 保存提交 15 秒（interval_s=15）
    await run(C, 'colabGrabAct("save-cfg", "")');
    const saved15 = calls.find(([u]) => u === "api/colab/pools/colab:boss/grab/settings");
    ok(!!saved15 && saved15[1]?.interval_s === 15 && saved15[1]?.default_wait_h === null && !("min_s" in saved15[1]) && !("min_min" in saved15[1]),
      "保存应提交单一 interval_s=15 并保留无限守候：" + JSON.stringify(saved15));

    // 手输 45 秒保存成功
    run(C, 'colabGrabInput({dataset: {cgrabf: "interval_s"}, value: "45"});');
    await run(C, 'colabGrabAct("save-cfg", "")');
    const saved45 = calls.filter(([u]) => u === "api/colab/pools/colab:boss/grab/settings").at(-1);
    ok(!!saved45 && saved45[1]?.interval_s === 45 && !run(C, "CGRAB.err"), "手输 45 秒应精确保存：" + JSON.stringify(saved45));

    // 非法 < 15 秒（如 14）或小数（如 15.5）前端应立即拦截不发请求
    const cntBefore = calls.length;
    run(C, 'CGRAB.cfg.interval_s = "14";');
    await run(C, 'colabGrabAct("save-cfg", "")');
    ok(calls.length === cntBefore && String(run(C, "CGRAB.err") || "").includes("15–3600"), "小于 15 秒应拦截并报中文错误");
    run(C, 'CGRAB.cfg.interval_s = "15.5";');
    await run(C, 'colabGrabAct("save-cfg", "")');
    ok(calls.length === cntBefore && String(run(C, "CGRAB.err") || "").includes("15–3600"), "非整数秒 15.5 应拦截不发请求");
  });

  ta("overview", "#1248 Colab 端到端走查 8 处体验精修：空壳池屏蔽与底部折叠入口、多池锚点、双主按钮/双反馈条去重、返回按钮、术语统一、副行间距/就地保存轻提示与告警胶囊去复读", async () => {
    const ovSnap = JSON.parse(JSON.stringify(J("overview_colab_auto_sync.json")));
    const now = ovSnap.generated;
    const zoeMe = {
      name: "zoe", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false,
      entry: "lan", entry_name: "内网", own: [], hosts: [], pools: [], tokens: [], scopes: ["read", "project"],
    };
    const shellZoe = {
      pool_id: "colab:zoe", owner: "zoe", label: "zoe 的 Colab 池",
      members: ["zoe"], member_weights: {zoe: 1.0}, member_cu_7d: {zoe: 0.0},
      shared: false, is_owner: true, concurrency_mode: "auto", max_concurrent: 5, effective_cap: 5,
      gpu_order: [], high_mem: false, default_timeout_min: 360, default_max_cu: null, idle_release_s: 3600,
      require_drive_sync: null, effective_require_drive_sync: false, has_custom_config: false,
      job_counts: {queued: 0, running: 0, stopping: 0, done: 0, failed: 0, verify: 0},
      active_leases: 0, warm_cards_count: 0, warm_cards: [], manual_online: [], adoptable_sessions: [],
      waiting: [], waiting_total: 0, balance: null, rate: null, active: null, updated: null,
      cu_summary: {total_cu: 0, by_user: {}, rows: []}, lots: [], subscription: null, expire_at: null,
      provider_online: false, provider_status: "stale", provider_frozen: false, lease_frozen: false,
      drive_share_protocol: 0, drive_setup_code: "upgrade_required", drive_share_ready: false,
      provider_info: {online: false, reconciled: false, last_seen: null, configured: false, drive_share_protocol: 0},
      grab_progress: {active: false, tasks: []}, grab_attention: null, pending_invites_count: 0,
    };
    const sharedBoss = {
      ...structuredClone(ovSnap.colab_pools[0]),
      pool_id: "colab:boss", owner: "boss", label: "Boss 共享池",
      is_owner: false, shared: true, members: ["boss", "zoe"],
      concurrency_mode: "auto", max_concurrent: 2, effective_cap: 2,
      balance: 60, rate: 0,
      member_stats: [{user: "boss", role: "owner", cu_total: 12, running: 0, queued: 0}, {user: "zoe", role: "member", cu_total: 0, running: 0, queued: 0}],
      cu_summary: {total_cu: 12, by_user: {boss: 12}, rows: []},
      waiting: [], waiting_total: 0, warm_cards: [], warm_cards_count: 0,
      my_drive: {state: "shared", folder_id: "fld-zoe-b", webViewLink: "https://drive.google.com/drive/folders/fld-zoe-b"},
    };
    const sharedAmy = {
      ...structuredClone(sharedBoss),
      pool_id: "colab:amy", owner: "amy", label: "Amy 共享池",
      members: ["amy", "zoe"], max_concurrent: 3, effective_cap: 3, balance: 40,
      member_stats: [{user: "amy", role: "owner", cu_total: 5, running: 0, queued: 0}, {user: "zoe", role: "member", cu_total: 2, running: 0, queued: 0}],
      cu_summary: {total_cu: 7, by_user: {amy: 5, zoe: 2}, rows: []},
      my_drive: {state: "shared", folder_id: "fld-zoe-a", webViewLink: "https://drive.google.com/drive/folders/fld-zoe-a"},
    };

    // 1 + 3. 已入池成员 + 未激活个人空壳池（shellZoe 排首位）：首屏只出真实共享池、不计空壳容量、底部收口折叠接入入口，且同卡去重双蓝色主按钮
    const snapOneReal = {
      ...structuredClone(ovSnap),
      hosts: [], projects: [], pool: null, fleet: null,
      colab_pools: [structuredClone(shellZoe), structuredClone(sharedBoss)],
      colab_invitation_count: 0, _colab_invitations: [],
    };
    const CMem = mkCtx(ovSrc, structuredClone(snapOneReal), {hash: "#/colab", filename: "overview.js", fetch: async u => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(snapOneReal)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(snapOneReal.colab_pools), invitations: []})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: zoeMe});
    CMem.RR = RR;
    page(CMem, "#/colab");
    await new Promise(r => setTimeout(r, 20));
    ok(run(CMem, 'colabIsUnactivatedShell(D.colab_pools[0], [])') === true, "未激活个人空壳池应被 colabIsUnactivatedShell 识别");
    ok(run(CMem, 'colabIsUnactivatedShell(D.colab_pools[1], [])') === false, "他人共享池绝不能判为空壳池");
    ok(run(CMem, 'colabIsUnactivatedShell(D.colab_pools[0], [{host: {id: "h1"}, wc: null, id: "h1"}])') === false, "有活跃主机时不误判为空壳池");
    ok(run(CMem, 'colabIsUnactivatedShell({...D.colab_pools[0], has_custom_config: true}, [])') === false, "保存过自定义配置的个人池不误判为空壳池");

    const hOneReal = el(CMem, "view").innerHTML;
    clean(hOneReal, "#1248 已入池成员屏蔽未激活空壳池");
    has(hOneReal, 'data-colab-pool="colab:boss"', "未开通个人池但已加共享池时 #/colab 自动落「共享池」展示真实共享池");
    ok(!hOneReal.includes('data-colab-pool="colab:zoe"'), "未激活空壳个人池绝不得渲染为池卡霸占首屏");
    ok(!hOneReal.includes("池主上手进度") && !hOneReal.includes("待升级供给端"), "已入池成员首屏不得被未激活空壳的池主进度或待升级标签干扰");
    ok(!hOneReal.includes("ent-sw-bar"), "仅 1 个真实池时不得因未激活空壳而渲染单选切换条");
    has(hOneReal, 'class="card colab-multi-ghost"');
    has(hOneReal, "支持加入多个共享 Colab 池");
    ok(hOneReal.indexOf("colab-multi-ghost") > hOneReal.lastIndexOf('data-colab-pool='), "邀请说明卡应在真实池之后");

    // 3. 成员清单展示且步骤 3 未完成时，全卡仅出现 1 个「复制给 AI 使用此池」主按钮（顶栏 .colab-top-acts 不重复渲染）
    const bossActs0 = hOneReal.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/)?.[1] || "";
    ok(!bossActs0.includes("复制给 AI 使用此池"), "成员上手清单步骤 3 展示主按钮时，池卡顶栏不得重复渲染同名蓝色主按钮：" + bossActs0);
    const aiBtnCnt0 = (hOneReal.match(/复制给 AI 使用此池/g) || []).length;
    ok(aiBtnCnt0 === 1, `成员上手清单未完成时整卡应恰有 1 个「复制给 AI 使用此池」主按钮，实际 ${aiBtnCnt0}`);
    const aiAttrCnt0 = (hOneReal.match(/data-colab-member-ai="colab:boss"/g) || []).length;
    ok(aiAttrCnt0 === 1, `整卡 data-colab-member-ai 应恰有 1 处，实际 ${aiAttrCnt0}`);

    // 成员跑过首单清单自动收起后，池卡顶栏仅保留「更多 ▾」，不再渲染泛用「复制给 AI」按钮（#1406）
    run(CMem, 'D.colab_pools[1].member_stats[1].cu_total = 1.5; render(false);');
    const hDoneMem = el(CMem, "view").innerHTML;
    ok(!hDoneMem.includes('data-colab-checklist="member"'), "成员跑过首单后清单应收起");
    const bossActsDone = hDoneMem.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/)?.[1] || "";
    ok(!bossActsDone.includes("复制给 AI") && !bossActsDone.includes("data-compute-ai="), "清单收起后池卡顶栏不再渲染泛用「复制给 AI」按钮：" + bossActsDone);
    ok((hDoneMem.match(/data-colab-member-ai="colab:boss"/g) || []).length === 0, "清单收起后整卡不应再留成员「复制给 AI」按钮");

    // 2. 多池（2 个共享池 + 1 个未激活空壳）：切换条只统计真实共享池（2 池、总上限 2+3=5），且下方仅单选单显 1 个池卡
    run(CMem, `D.colab_pools.push(${JSON.stringify(sharedAmy)}); render(false);`);
    const hMulti = el(CMem, "view").innerHTML;
    clean(hMulti, "#1248/#1376 多池单选切换条与单选单显");
    has(hMulti, "共 2 个 Colab 池", "单选切换条池数必须排除未激活空壳池");
    has(hMulti, "活跃 <b>0/5</b> 张", "总上限必须仅统计真实池 2+3=5（排除空壳默认 5 张）");
    has(hMulti, "余额合计 <b>100.0</b> CU", "余额合计应为 60+40=100 CU");
    has(hMulti, 'class="ent-sw-list"');
    has(hMulti, 'href="#/colab/shared/colab%3Aboss"');
    has(hMulti, 'href="#/colab/shared/colab%3Aamy"');
    ok(!hMulti.includes('data-ent-id="colab:zoe"'), "未激活空壳池不得出现在单选切换条里");
    has(hMulti, 'data-colab-pool="colab:boss"', "默认渲染首个共享 Colab 池");
    ok(!hMulti.includes('data-colab-pool="colab:amy"'), "单选单显：未选中的 Colab 池不渲染");
    const hAmy = page(CMem, "#/colab/shared/colab%3Aamy");
    has(hAmy, 'data-colab-pool="colab:amy"', "路由直达 #/colab/shared/colab%3Aamy 仅渲染 Amy 池");
    ok(!hAmy.includes('data-colab-pool="colab:boss"'), "切到 Amy 池后不再渲染 Boss 池");
    has(hAmy, 'href="#/colab/shared/colab%3Aamy" data-ent-sw="1" data-ent-id="colab:amy" aria-current="page"');
    const hColabFb = page(CMem, "#/colab/shared/colab%3Agone");
    has(hColabFb, 'data-colab-pool="colab:boss"', "URL 目标 Colab 池不存在时静默回落到首个可用池");
    page(CMem, "#/colab");

    // 7a. 池卡副行使用 .colab-pool-sub（display:block 消除 flex gap 空白）
    has(hMulti, 'class="pool-top-sub colab-pool-sub sm mut"', "Colab 池卡副行应挂 .colab-pool-sub 消除异常空白");

    // 顶栏两栏选项卡（我的池 N | 共享池 M，去掉「全部」）与路由兼容
    // 保持在常规到期文案分支，临期三天内会改用预警文案。
    const expDate = new Date((now + 14 * 86400) * 1000).toISOString().slice(0, 10);
    const ownZoe = {...shellZoe, has_custom_config: true, next_lot: {exp_date: expDate}};
    const switchPools = (href, pools, mineCnt, sharedCnt, expectOn) => {
      run(CMem, `D.colab_pools = ${JSON.stringify(pools)}`);
      page(CMem, href);
      const top = el(CMem, "top").innerHTML;
      ok(!top.includes(">全部<"), "Colab 顶栏已去掉冗余「全部」选项卡");
      has(top, `class="ftab on" href="#/colab/${expectOn}" aria-current="page"`);
      if (mineCnt > 0) has(top, `我的池<span class="ct">${mineCnt}</span>`);
      else has(top, '我的池</a>');
      has(top, `共享池<span class="ct">${sharedCnt}</span>`);
      ok(run(CMem, 'navModel(route()).top.find(x => x.k === "colab").on'), "侧栏保持选中");
      ok(run(CMem, 'pageHref(route())') === href, "刷新保留选项卡");
      return el(CMem, "view").innerHTML;
    };
    const mixed = [{...ownZoe, shared: true, members: ["zoe", "amy"]}, sharedBoss, sharedAmy];
    const defMine = switchPools("#/colab", mixed, 1, 2, "mine");
    has(defMine, 'data-colab-pool="colab:zoe"');
    has(defMine, `${expDate} 到期`, "到期日期与「到期」之间应有空格");
    ok(!defMine.includes(`${expDate}到期`), "不得粘连到期空格");
    ok(!/colab-multi-ghost|ent-sw-bar|data-colab-pool="colab:(boss|amy)"/.test(defMine), "「我的池」不堆砌冗余底部虚线引导卡");
    const mine = switchPools("#/colab/mine", mixed, 1, 2, "mine");
    has(mine, 'data-colab-pool="colab:zoe"');
    const others = switchPools("#/colab/shared", mixed, 1, 2, "shared");
    has(others, "共 2 个 Colab 池");
    has(others, "余额合计 <b>100.0</b> CU");
    has(others, "支持加入多个共享 Colab 池");
    ok(!others.includes('data-colab-pool="colab:zoe"'), "不含自己开放共享的池");
    for (const drawer of ["colabGrab", "colabEdit"]) {
      ok(run(CMem, `withBg({}, route(DH.${drawer}("colab:boss"), route())).bg`) === "#/colab/shared", "抽屉记住共享池底页");
    }
    const pending = [shellZoe, sharedBoss];
    const defShared = switchPools("#/colab", pending, 0, 1, "shared");
    has(defShared, 'data-colab-pool="colab:boss"', "未开通个人池但有共享池时 #/colab 默认落「共享池」");
    const setup = switchPools("#/colab/mine", pending, 0, 1, "mine");
    has(setup, 'data-colab-shell-steps="colab:zoe"');
    ok(!/shell-guide-toggle|data-colab-pool=/.test(setup), "直接展示接入步骤");
    const joined = switchPools("#/colab/shared", pending, 0, 1, "shared");
    has(joined, 'data-colab-pool="colab:boss"');
    has(joined, "支持加入多个共享 Colab 池");
    ok(!/shell-guide-toggle|ent-sw-bar/.test(joined), "单个共享池只附邀请说明");
    has(switchPools("#/colab/shared", [ownZoe], 1, 0, "shared"), "暂未加入他人共享的 Colab 池");
    has(switchPools("#/colab/shared", [shellZoe], 0, 0, "shared"), "暂未加入他人共享的 Colab 池");
    has(switchPools("#/colab", [shellZoe], 0, 0, "mine"), 'data-colab-empty-guide="1"');
    // CU 消耗维度渲染贴底圆角柱状图 .ph-bar（非悬空折线点），GPU 维度保持折线
    const cuChart = run(CMem, `colabHistLineSvg({pool_id:"colab:zoe", label:"Zoe"}, {ts:[${now - 7200}, ${now - 3600}, ${now}], bucket_s:3600, covered_buckets:2, metrics:{cu:[1.2, null, 2.4]}, summary:{cu:{total:3.6, peak:2.4}}}, {tab:"cu", range:"24h", focus:null}).svg`);
    has(cuChart, 'class="ph-bar"');
    ok(!cuChart.includes('class="ph-solo"'), "CU 消耗柱状图不应再出现孤立悬空圆点");

    const cuLine = {}, cuDot = {style: {}};
    const cuSvg = {
      dataset: {phg: /data-phg="([^"]+)"/.exec(cuChart)[1]},
      closest: sel => sel === "svg.ph-svg" ? cuSvg : null,
      getBoundingClientRect: () => ({left: 10, width: 300}),
      querySelector: sel => sel === ".ph-xh" ? {setAttribute: (k, v) => { cuLine[k] = Number(v); }} : null,
      parentElement: {querySelector: () => cuDot},
    };
    const hoverCu = run(CMem, "TIPS.hover");
    for (const [x, i, tip] of [[90, 0, "1.2 CU"], [100, 1, "该时段无记录"], [200, 2, "2.4 CU"], [300, 2, "2.4 CU"]]) {
      has(hoverCu({target: cuSvg, clientX: 10 + x})[0], tip, "CU 悬停应命中所在小时");
      const center = (i + 0.5) / 3;
      ok(Math.abs(cuLine.x1 - 500 * center) < 0.06 && cuLine.x1 === cuLine.x2, "竖线应对准桶中心");
      ok(i === 1 ? cuDot.hidden : !cuDot.hidden && Math.abs(parseFloat(cuDot.style.left) - 100 * center) < 0.01, "定位点应居中，空桶隐藏");
    }

    // 4 + 5 + 6. 抽屉反馈条防背景重复、返回设置不截断、术语待接受与池主行无未设邮箱
    const bossMe = {...ADMIN_ME, name: "boss", account: true};
    const editSnap = structuredClone(ovSnap);
    editSnap._colab_members = {
      "colab:boss": {
        active: [
          {user: "boss", role: "owner", google_email: null, drive_share: null},
          {user: "amy", role: "member", google_email: "amy@example.test", drive_share: {state: "shared"}},
          {user: "bob", role: "member", google_email: null, drive_share: {state: "needs_email"}},
        ],
        pending: [{user: "helen", invite_id: "inv-801", invited_at: now - 120, status: "pending"}],
        revocations: [],
      },
    };
    const CBoss = mkCtx(ovSrc, editSnap, {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(editSnap)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: structuredClone(editSnap.colab_pools), invitations: []})};
      if (u.endsWith("/host")) return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", is_owner: true, provider: {online: true, configured: true}, targets: [], grab: {tasks: [], history: [], settings: {interval_s: 30, default_wait_h: null}}})};
      if (u.endsWith("/members")) return {ok: true, status: 200, json: async () => structuredClone(editSnap._colab_members["colab:boss"])};
      if (u.endsWith("/config") && o?.method === "POST") return {ok: true, status: 200, json: async () => ({ok: true})};
      if (u.endsWith("/grab/settings") && o?.method === "POST") return {ok: true, status: 200, json: async () => ({ok: true})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: bossMe});
    CBoss.RR = RR;
    page(CBoss, "#/colab");
    run(CBoss, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 25));
    const hEditDrw = el(CBoss, "drwp").innerHTML;
    clean(hEditDrw, "#1248 池主成员抽屉术语与池主行");
    has(hEditDrw, "待接受邀请");
    has(hEditDrw, ">待接受<");
    has(hEditDrw, "待接受 1");
    has(hEditDrw, "已发出待接受邀请的账号已锁定");
    ok(!hEditDrw.includes("待确认"), "池主成员抽屉不得残留「待确认」术语");
    ok(run(CBoss, 'colabInviteLockedBadges(CED).helen') === "待接受", "邀请选择器锁定标签应统一为「待接受」");
    const ownerRow = hEditDrw.match(/data-colab-active-member="boss"[\s\S]*?<\/div>\s*<\/div>/)?.[0] || "";
    has(ownerRow, "池主", "池主正式成员行应展示池主标签");
    ok(!ownerRow.includes("未设邮箱"), "池主正式成员行不得显示误导性的「未设邮箱」：" + ownerRow);
    const bobRow = hEditDrw.match(/data-colab-active-member="bob"[\s\S]*?<\/div>\s*<\/div>/)?.[0] || "";
    has(bobRow, "未设邮箱", "非池主无邮箱成员行仍应如实显示「未设邮箱」");

    // 4. 在设置抽屉保存配置：抽屉内展示反馈条，但背景主页面 #view 不重复渲染 .rn-state；关闭抽屉后背景正常展示
    run(CBoss, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    run(CBoss, 'CED.form.label = "Boss 新名";');
    await run(CBoss, 'colabEditAct("save")');
    await new Promise(r => setTimeout(r, 15));
    has(el(CBoss, "drwp").innerHTML, "已保存 Colab 池配置", "编辑抽屉内部应展示保存反馈");
    ok(!el(CBoss, "view").innerHTML.includes("已保存 Colab 池配置"), "抽屉打开且已展示反馈条时，背景主页面不得重复渲染同一条操作提示");
    run(CBoss, 'closeDrw()');
    has(el(CBoss, "view").innerHTML, "已保存 Colab 池配置", "关闭抽屉后主页面应正常展示有效反馈条");

    // 5. 从编辑池抽屉跳进自动抢卡抽屉：左上角返回按钮为简洁「返回设置」（不截断），且保存自动抢卡配置同样不双条反馈
    run(CBoss, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    run(CBoss, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 20));
    ok(run(CBoss, 'dBackLabel("#/colab/edit/colab%3Aboss")') === "设置", "编辑 Colab 池抽屉的返回标签应为简洁的「设置」");
    const hGrabDrw = el(CBoss, "drwp").innerHTML;
    clean(hGrabDrw, "#1248 抢卡抽屉返回设置");
    has(hGrabDrw, ">返回设置<", "自动抢卡抽屉左上角应显示完整「返回设置」");
    ok(!hGrabDrw.includes("返回编辑 Colab"), "自动抢卡抽屉不得再出现过长截断的「返回编辑 Colab...」");
    await run(CBoss, 'colabGrabAct("save-cfg", "")');
    await new Promise(r => setTimeout(r, 15));
    has(el(CBoss, "drwp").innerHTML, "已保存自动抢卡配置");
    ok(!el(CBoss, "view").innerHTML.includes("已更新自动抢卡配置"), "抢卡抽屉展示反馈条时，背景主页面不得重复渲染 CMSG");

    // 6 + 7b + 7c. 零池文案、无障碍命名与就地保存邮箱后同行绿字轻提示（无全宽灰底 .rn-state 大条）
    const zeroOnlySnap = {...structuredClone(snapOneReal), colab_pools: [structuredClone(shellZoe)]};
    let zoeGe = null;
    const CZero = mkCtx(ovSrc, zeroOnlySnap, {hash: "#/colab", filename: "overview.js", fetch: async (u, o) => {
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(zeroOnlySnap)};
      if (u === "api/colab/pools") return {ok: true, status: 200, json: async () => ({ok: true, pools: [structuredClone(shellZoe)], invitations: []})};
      if (u === "api/account/google-email" && o?.method === "POST") {
        zoeGe = JSON.parse(o.body || "{}").google_email || null;
        return {ok: true, status: 200, json: async () => ({ok: true, google_email: zoeGe, revision: 1, affected_pools: 0})};
      }
      if (u === "api/account/google-email") return {ok: true, status: 200, json: async () => ({ok: true, google_email: zoeGe, revision: zoeGe ? 1 : 0})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    }, me: zoeMe});
    CZero.RR = RR;
    page(CZero, "#/colab");
    await new Promise(r => setTimeout(r, 15));
    const hZeroCards = el(CZero, "view").innerHTML;
    has(hZeroCards, 'aria-label="用别人共享的 Colab（展开或收起步骤）"');
    has(hZeroCards, 'aria-label="接入自己的 Colab（展开或收起步骤）"');
    run(CZero, 'colabPoolAct("guide-role", {role: "member"})');
    const hZeroMem = el(CZero, "view").innerHTML;
    has(hZeroMem, "入池后自动同步进度");
    has(hZeroMem, "请池主在池「设置」里邀请你");
    ok(!hZeroMem.includes("入池后自动切入池卡继续打勾") && !hZeroMem.includes("请这人在池「设置」里邀请你"), "零池成员步骤文案不得残留生硬旧表述");
    run(CZero, 'colabGuideEmailInput({dataset: {colabGeIn: "guide"}, value: "zoe@example.test"})');
    await run(CZero, 'colabGuideEmailSave("guide")');
    await new Promise(r => setTimeout(r, 15));
    const hGeSaved = el(CZero, "view").innerHTML;
    has(hGeSaved, 'class="colab-ge-saved sm">已保存</span>', "就地保存邮箱后应在徽章同行右侧轻巧显示绿字「已保存」");
    ok(!hGeSaved.includes('<div class="rn-state">已保存 Google 邮箱</div>'), "已绑定态不得再渲染占满全宽的灰底「已保存 Google 邮箱」大条");

    // 8. 供给端告警条标题与状态胶囊绝不复读（全分支校验）
    const bannerCases = [
      ["rescuing", {pool_id: "colab:p1", is_owner: true, provider_online: false, provider_frozen: true, supply_alert: "rescuing", rescue_count: 1, rescue_until: now + 600}],
      ["release_unconfirmed", {pool_id: "colab:p2", is_owner: true, provider_online: true, supply_alert: "release_unconfirmed", managed_unconfirmed: 1}],
      ["offline_risk", {pool_id: "colab:p3", is_owner: true, provider_online: false, provider_frozen: true, supply_alert: "offline", managed_unconfirmed: 2}],
      ["reconciling", {pool_id: "colab:p4", is_owner: true, provider_online: false, provider_status: "reconciling", supply_alert: "reconciling"}],
      ["offline_frozen_owner", {pool_id: "colab:p5", is_owner: true, provider_online: false, provider_frozen: true, managed_unconfirmed: 0}],
      ["offline_frozen_member", {pool_id: "colab:p6", is_owner: false, provider_online: false, provider_frozen: true}],
      ["stale", {pool_id: "colab:p7", is_owner: true, provider_online: false, provider_status: "stale", provider_info: {configured: true, last_seen: now - 150}}],
      ["offline_member", {pool_id: "colab:p8", is_owner: false, provider_online: false, provider_status: "offline", provider_info: {configured: true, last_seen: now - 200}}],
    ];
    for (const [name, pCase] of bannerCases) {
      const bh = run(CBoss, `colabSupplyBanner(${JSON.stringify(pCase)}, ${now})`);
      const m = bh.match(/<div class="colab-supply-hd">\s*<b>([^<]+)<\/b>\s*<span class="badge [^"]+">([^<]+)<\/span>/);
      ok(!!m, `${name} 应渲染供给告警横幅头：${bh}`);
      const [, titleTxt, badgeTxt] = m;
      ok(titleTxt !== badgeTxt && !titleTxt.includes(badgeTxt) && !badgeTxt.includes(titleTxt),
        `${name} 横幅标题「${titleTxt}」与状态胶囊「${badgeTxt}」不得复读`);
    }

    // CSS 回归检查
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCss, ".colab-pool-sub { display: block;");
    has(ovCss, ".colab-ge-saved { color: var(--ok);");
    has(ovCss, ".ent-sw-list {");
    has(ovCss, ".ent-sw-item.on {");
    has(ovCss, ".colab-multi-ghost { border-style: dashed;");
    has(ovCss, ".colab-mydrive-bar.is-acc {");
    has(ovCss, ".nsec { display: flex; align-items: center; gap: 6px; height: 30px; flex: none;");
    has(ovCss, ".nav { display: flex; align-items: center; gap: 10px; height: 36px; flex: none;");
  });
  ta("overview", "#1193 Colab 供给侧 google-colab-cli 温和升级提示：仅池主可见、不触红点、共享成员不渲染", async () => {
    const now = OVEPH.generated;
    const basePool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice 共享池",
      members: ["alice", "bob"], shared: true, is_owner: true,
      max_concurrent: 2, effective_cap: 2, concurrency_mode: "auto",
      gpu_order: ["L4"], high_mem: false, default_timeout_min: 180, default_max_cu: null, idle_release_s: 3600,
      queues_count: 1, job_counts: {queued: 0, running: 0, stopping: 0, done: 2, failed: 0, verify: 0},
      active_leases: 0, balance: 80, rate: 0, active: 0, updated: now - 30, sync_stale: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      drive_share_protocol: 1, sync_protocol: 1, drive_scope_level: "full",
      drive_share_ready: true, drive_sync_ready: true, drive_setup_code: "ready", drive_checked_at: now - 30,
      provider_info: {
        online: true, reconciled: true, configured: true, guard_version: 1, sessions_complete: true, last_seen: now - 10,
        colab_cli: {version: "0.7.9", latest: "0.8.2", min_version: "0.8.0", outdated: true, update_available: true, checked_at: now - 30},
      },
      warm_cards_count: 0, warm_cards: [], manual_online: [], adoptable_sessions_count: 0, adoptable_sessions: [],
      grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0}, grab_attention: null, grab_progress: null,
      waiting: [], waiting_total: 0, member_stats: [{user: "alice", role: "owner", cu_total: 1, running: 0, queued: 0}],
      drive_summary: {shared: 0, by_user: {}, trash: 0}, cu_summary: {total_cu: 1, by_user: {alice: {total: 1}}, rows: []},
    };
    const mkSnap = pool => ({
      ...structuredClone(OVEPH), hosts: [], ephemeral_ended: [], colab_invitation_count: 0,
      colab_pools: [structuredClone(pool)],
    });
    const meOwner = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "public", entry_name: "公网", own: [], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const meMember = {...meOwner, name: "bob"};

    // 1. 池主旧版（<0.8.0）：温和提示 + 一键复制升级命令，不标红，不触发侧边栏红点
    const COld = mkCtx(ovSrc, mkSnap(basePool), {hash: "#/colab", filename: "overview.js", me: meOwner});
    COld.RR = RR;
    const hOld = page(COld, "#/colab");
    clean(hOld, "#1193 池主旧版 CLI 提示");
    has(hOld, 'data-colab-cli-hint="colab:alice" data-cli-kind="outdated"');
    has(hOld, "CLI 建议升级");
    has(hOld, "当前 0.7.9，最低要求 0.8.0，已有新版 0.8.2");
    has(hOld, 'data-copy="pip install -U google-colab-cli"');
    ok(!hOld.includes('data-colab-cli-hint="colab:alice" data-cli-kind="outdated"') || !hOld.includes("colab-cli-hint is-bad"), "CLI 升级提示不得标红");
    ok(run(COld, "colabNavAlerts()") === 0, "google-colab-cli 升级提示绝不可触发侧边栏红点");

    // 2. 池主检测到新版（0.8.1 -> 0.8.2）：中性蓝色温和提示，同样不触发红点
    const updPool = structuredClone(basePool);
    updPool.provider_info.colab_cli = {version: "0.8.1", latest: "0.8.2", min_version: "0.8.0", outdated: false, update_available: true, checked_at: now - 10};
    const CUpd = mkCtx(ovSrc, mkSnap(updPool), {hash: "#/colab", filename: "overview.js", me: meOwner});
    CUpd.RR = RR;
    const hUpd = page(CUpd, "#/colab");
    has(hUpd, 'class="colab-mydrive-bar colab-cli-hint is-acc" data-colab-cli-hint="colab:alice" data-cli-kind="update"');
    has(hUpd, "0.8.1 → 0.8.2");
    has(hUpd, 'data-copy="pip install -U google-colab-cli"');
    ok(run(CUpd, "colabNavAlerts()") === 0, "新版 CLI 提示绝不可触发侧边栏红点");

    // 3. 池主已是最新：不渲染提示条
    const okPool = structuredClone(basePool);
    okPool.provider_info.colab_cli = {version: "0.8.2", latest: null, min_version: "0.8.0", outdated: false, update_available: false, checked_at: now - 10};
    const COk = mkCtx(ovSrc, mkSnap(okPool), {hash: "#/colab", filename: "overview.js", me: meOwner});
    COk.RR = RR;
    ok(!page(COk, "#/colab").includes("data-colab-cli-hint"), "最新版不应渲染 CLI 升级提示");

    // 4. 非池主共享成员：即使脏数据带入 colab_cli，前端也绝不渲染
    const memPool = structuredClone(basePool);
    memPool.is_owner = false;
    const CMem = mkCtx(ovSrc, mkSnap(memPool), {hash: "#/colab", filename: "overview.js", me: meMember});
    CMem.RR = RR;
    const hMem = page(CMem, "#/colab");
    ok(!hMem.includes("data-colab-cli-hint"), "非池主共享成员绝不可渲染 CLI 升级提示");
    ok(!hMem.includes("pip install -U google-colab-cli"), "非池主共享成员页面绝不可出现 CLI 升级命令");
    ok(run(CMem, `colabCliVersionMeta(${JSON.stringify(memPool)}) === null`), "非池主 colabCliVersionMeta 必须返回 null");

    // 5. 池主接入提示词写明 >= 0.8.0 与升级前征得同意（具体升级命令收进 colab.md）
    const ownerPrompt = run(COld, 'colabOwnerOnboardPrompt("colab:alice", D.colab_pools[0])');
    has(ownerPrompt, ">= 0.8.0");
    has(ownerPrompt, "升级前征得我同意");
    has(ownerPrompt, "colab.md");
  });

  t("overview", "#1283 在线实例卡片对齐结构、池主待升级黄色横幅、从未接入不误标、非池主隐藏升级黄标与清理旧 colab sync 文案", () => {
    const now = OVEPH.generated || 1760000000;
    const meOwner = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const meMember = {...meOwner, name: "bob"};
    const meAdminMember = {name: "admin1", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};

    const mkPool = overrides => ({
      pool_id: "colab:alice", owner: "alice", label: "Alice 共享池",
      members: ["alice", "bob", "admin1"], shared: true, is_owner: true,
      concurrency_mode: "auto", max_concurrent: 4, effective_cap: 4,
      detected_cap: 2, gpu_order: ["A100", "L4"], high_mem: false,
      default_timeout_min: 360, idle_release_s: 300, has_custom_config: true,
      balance: 82.5, rate: 1.5, active: 1, updated: now - 3600,
      sync_stale: {reason: "age", age_s: 3600},
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      drive_share_protocol: 0, sync_protocol: 0, drive_scope_level: "none",
      drive_share_ready: false, drive_sync_ready: false, drive_setup_code: "upgrade_required", drive_checked_at: now - 60,
      provider_info: {
        online: true, reconciled: true, configured: true, guard_version: 0, sessions_complete: true, last_seen: now - 60,
        drive_share_protocol: 0, sync_protocol: 0, drive_scope_level: "none",
        drive_share_ready: false, drive_sync_ready: false, drive_setup_code: "upgrade_required", drive_checked_at: now - 60,
      },
      warm_cards_count: 1,
      warm_cards: [{
        host_id: "colab-very-long-instance-id-9876543210",
        session_name: "colab-very-long-session-title-a100-hm-01",
        accel: "A100", high_mem: true, state: "busy", reuse_count: 3,
        project: "proj-a", jobs_name: "jobs.txt", job_name: "exp_long", attempt_id: "att-1",
        cu_rate: 11.77, guard_version: 1, started_at: now - 600, timeout_min: 120,
      }],
      adoptable_sessions: [{name: "manual-long-colab-session-name-02", accel: "T4", high_mem: false, host_id: "colab-man-02"}],
      waiting: [], waiting_total: 0, job_counts: {queued: 0, running: 1, done: 2, failed: 0},
      member_stats: [{user: "alice", role: "owner", cu_total: 12, running: 1, queued: 0}, {user: "bob", role: "member", cu_total: 4, running: 0, queued: 0}],
      drive_summary: {shared: 0, by_user: {}, trash: 0}, cu_summary: {total_cu: 16, by_user: {alice: {total: 12}, bob: {total: 4}}, rows: []},
      ...overrides,
    });
    const mkSnap = pool => ({
      ...structuredClone(OVEPH),
      hosts: [{
        id: "colab-very-long-instance-id-9876543210", label: "colab-very-long-session-title-a100-hm-01",
        ephemeral: true, kind: "colab", colab_pool: "colab:alice", worker_up: true, ok: true,
        status: {info: {gpus: [{name: "NVIDIA A100-SXM4-40GB", util: 88, used: 24576, total: 40960}], mem: {used: 18, limit: 83}, nproc: 12, cpu_used: 4.5}},
      }],
      ephemeral_ended: [], colab_invitation_count: 0,
      colab_pools: [structuredClone(pool)],
    });

    // 1. 池主在线旧版待升级：展示醒目黄色操作横幅（含 AI 自动升级 + 手动折叠）且不回弹 4 步新手清单，不重复出 colabDriveSetupStrip
    const COwnOn = mkCtx(ovSrc, mkSnap(mkPool({})), {hash: "#/colab", filename: "overview.js", me: meOwner});
    COwnOn.RR = RR;
    const hOwnOn = page(COwnOn, "#/colab");
    clean(hOwnOn, "#1283 池主在线旧版供给端");
    has(hOwnOn, 'class="colab-supply-banner is-warn colab-upgrade-banner" data-colab-upgrade-banner="colab:alice"');
    has(hOwnOn, "复制给 AI 自动升级");
    has(hOwnOn, "不用 AI，手动升级命令");
    has(hOwnOn, "labmon update");
    has(hOwnOn, "labmon colab host install --pool colab:alice");
    ok(!hOwnOn.includes('data-colab-checklist="owner"'), "旧版待升级老池不应回弹 4 步新手清单");
    ok(!hOwnOn.includes('data-colab-drive-setup="colab:alice"'), "已展示黄色升级横幅时不得重复渲染 colabDriveSetupStrip");
    const upPrompt = run(COwnOn, 'colabOwnerDrivePrompt("colab:alice", D.colab_pools[0])');
    has(upPrompt, "labmon update", "AI 升级提示词必须包含 labmon update");
    has(upPrompt, "labmon colab host install --pool colab:alice", "AI 升级提示词必须包含重装常驻守护命令");

    // 2. 在线 Colab 实例卡片排版结构：.prc-title 包圆点与带 title 全称的 .prc-nm，右侧 .prc-meta，底栏 .prc-ft-l + .prc-acts
    has(hOwnOn, '<span class="prc-title"><span class="cdot"');
    has(hOwnOn, '<b class="prc-nm" title="colab-very-long-session-title-a100-hm-01">');
    has(hOwnOn, '</span><span class="prc-meta"><span class="prc-sp num">');
    has(hOwnOn, '<span class="prc-ft-l sm mut" title="colab-very-long-instance-id-9876543210">');
    has(hOwnOn, '<b class="colab-manual-nm" title="manual-long-colab-session-name-02">manual-long-colab-session-name-02</b>');
    // 同步核对共有算力池同款 .prc 卡片结构
    const CPool = mkCtx(ovSrc, structuredClone(OV), {hash: "#/pool", filename: "overview.js", me: meAdminMember});
    CPool.RR = RR;
    const hPool = page(CPool, "#/pool");
    has(hPool, '<span class="prc-title"><span class="cdot"', "共有算力池同款 .prc 卡片也应使用 .prc-title 包装圆点与标题");
    has(hPool, '<span class="prc-meta">', "共有算力池同款 .prc 卡片右侧规格与状态应使用 .prc-meta");

    // 3. 池主离线旧版待升级（含仅 guard_version=0 场景）：离线时依然展示黄色升级横幅，余额过时提示改自动刷新且不含 labmon colab sync
    const offLegacy = mkPool({
      provider_online: false, provider_status: "offline",
      provider_info: {
        online: false, reconciled: false, configured: true, guard_version: 0, sessions_complete: false, last_seen: now - 900,
        drive_share_protocol: 1, sync_protocol: 1, drive_scope_level: "full",
        drive_share_ready: true, drive_sync_ready: true, drive_setup_code: "ready", drive_checked_at: now - 900,
      },
      drive_share_protocol: 1, sync_protocol: 1, drive_scope_level: "full",
      drive_share_ready: true, drive_sync_ready: true, drive_setup_code: "ready", drive_checked_at: now - 900,
    });
    const COwnOff = mkCtx(ovSrc, mkSnap(offLegacy), {hash: "#/colab", filename: "overview.js", me: meOwner});
    COwnOff.RR = RR;
    const hOwnOff = page(COwnOff, "#/colab");
    clean(hOwnOff, "#1283 池主离线旧版 guard_version=0");
    has(hOwnOff, 'data-colab-upgrade-banner="colab:alice"', "供给端离线且 guard_version<1 时仍必须展示黄色升级横幅");
    has(hOwnOff, "复制给 AI 自动升级");
    has(hOwnOff, "余额数据已过时 · 恢复本机供给端后自动刷新");
    ok(!hOwnOff.includes("运行 <code>labmon colab sync</code> 刷新"), "池主受管池离线过时不应再展示旧 labmon colab sync 刷新文案");

    // 4. 从未接入供给端的新池（!provider_online && !last_seen && 无旧版 guard_version）：不误挂「待升级供给端」黄标与升级横幅
    const neverConnPool = mkPool({
      provider_online: false, provider_status: "offline",
      drive_share_protocol: 0, drive_setup_code: "upgrade_required", drive_checked_at: 0,
      provider_info: {online: false, reconciled: false, configured: false, last_seen: null, guard_version: null, drive_share_protocol: 0, drive_setup_code: "upgrade_required", drive_checked_at: 0},
      warm_cards: [], warm_cards_count: 0, adoptable_sessions: [],
    });
    const CNever = mkCtx(ovSrc, mkSnap(neverConnPool), {hash: "#/colab", filename: "overview.js", me: meOwner});
    CNever.RR = RR;
    const hNever = page(CNever, "#/colab");
    clean(hNever, "#1283 从未接入供给端的新池");
    ok(!hNever.includes("待升级供给端"), "从未接入供给端的新池绝不可误挂「待升级供给端」黄标");
    ok(!hNever.includes("data-colab-upgrade-banner"), "从未接入供给端的新池绝不可展示待升级横幅");

    // 5. 普通成员与非池主管理员：隐藏顶栏「待升级供给端」黄标与升级按钮，副行保留无害只读说明，彻底隐藏 labmon colab sync
    for (const [label, viewer] of [["普通成员", meMember], ["非池主管理员", meAdminMember]]) {
      const memViewPool = mkPool({
        is_owner: false, provider_online: false, provider_status: "offline",
        balance: null, updated: now - 3600,
      });
      const CM = mkCtx(ovSrc, mkSnap(memViewPool), {hash: "#/colab", filename: "overview.js", me: viewer});
      CM.RR = RR;
      const hM = page(CM, "#/colab");
      clean(hM, `#1283 ${label}只读隔离`);
      ok(!hM.includes(">待升级供给端<"), `${label}顶栏不得展示「待升级供给端」技术黄标`);
      ok(!hM.includes("data-colab-upgrade-banner"), `${label}不得展示池主黄色升级横幅`);
      ok(!hM.includes("复制给 AI 自动升级"), `${label}不得展示升级按钮`);
      has(hM, "池主供给端待升级（不影响算力排队）", `${label}副行应保留清晰无害的只读说明`);
      has(hM, "余额数据已过时（等待池主供给端同步）", `${label}过时余额应提示等待池主供给端同步`);
      ok(!hM.includes("labmon colab sync"), `${label}页面绝不可出现 labmon colab sync 命令`);
    }

    // 6. CSS 规则门禁：.prc-title / .prc-ft margin-top:auto / .prc-acts flex:none / [data-colab-pool] scroll-margin-top
    const css = require("fs").readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(css, ".prc-title { display: inline-flex; align-items: center;");
    has(css, ".prc-ft { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto;");
    has(css, ".prc-acts { display: inline-flex; align-items: center; justify-content: flex-end; gap: 4px; flex-wrap: wrap; flex: none; }");
    has(css, "[data-colab-pool] { scroll-margin-top:");
  });

  t("overview", "#1373 Colab 池页近期已结束历史实例展示、池过滤、切换与复用详情抽屉", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const meBoss = {name: "boss", account: "boss", admin: true, write: true, own: ["proj-a", "proj-b"]};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab/mine", filename: "overview.js", me: meBoss});
    C.RR = RR;

    // 1. 精准按所属 Colab 池过滤：colab:boss 仅得 2 条，不混入未绑定或 colab:carol 的记录
    const bossIds = run(C, 'colabPoolEndedEntries(D.colab_pools.find(p => p.pool_id === "colab:boss")).map(e => e.id)');
    ok(bossIds.join(",") === "colab-boss-ended-ok,colab-boss-ended-lost", "colab:boss 应仅筛选本池 2 条并按结束时间倒序排列");
    const carolIds = run(C, 'colabPoolEndedEntries(D.colab_pools.find(p => p.pool_id === "colab:carol")).map(e => e.id)');
    ok(carolIds.join(",") === "colab-carol-ended-ok", "colab:carol 应仅筛选本池 1 条");

    // 2. 分段开关直接并入「Colab 实例」常驻标题行右侧，无折叠壳、不重复渲染顶部手工实例
    const hMine = page(C, "#/colab/mine");
    clean(hMine, "#1373 colab:boss 在线态");
    ok(!hMine.includes("colab-racks-bar"), "不应再渲染独立占行的 .colab-racks-bar");
    ok(!hMine.includes('data-cfold="colab-racks:'), "Colab 实例区不应再使用折叠壳 data-cfold");
    const manualBarMine = hMine.match(/<div class="colab-manual-banner" data-colab-manual-banner="colab:boss">([\s\S]*?)<\/div>\s*<div class="colab-(?:supply|upgrade|drive|cli|grab|onboard)|<div class="colab-manual-banner" data-colab-manual-banner="colab:boss">([\s\S]*?)<div class="pool-ws-grid">/);
    ok(!!manualBarMine, "有未收编手工实例时应在顶部渲染 colab-manual-banner");
    has(manualBarMine[0], "待收编手工实例 · 3 台");
    const racksSecMine = hMine.match(/<section class="colab-racks-sec" data-colab-racks="colab:boss">([\s\S]*?)<\/section>/);
    ok(!!racksSecMine, "colab:boss 应渲染常驻 colab-racks-sec");
    ok(!racksSecMine[1].includes("data-colab-manual-src"), "底部 Colab 实例区不应重复渲染待收编手工卡");
    const racksHdMine = racksSecMine[1].match(/<div class="colab-racks-hd">([\s\S]*?)<\/div>\s*<div class="colab-racks-body">/);
    ok(!!racksHdMine, "colab:boss 应渲染 colab-racks-hd 标题行");
    ok(!racksHdMine[1].includes("在线 2 台") && !racksHdMine[1].includes("近期历史 2 台") && !racksHdMine[1].includes("可收编"), "有分段开关时左栏不重复拼在线/历史/手工计数");
    has(racksHdMine[1], 'class="seg colab-racks-seg"');
    has(racksHdMine[1], 'data-cp-act="racks-tab" data-cpid="colab:boss" data-tab="live"');
    has(racksHdMine[1], 'data-cp-act="racks-tab" data-cpid="colab:boss" data-tab="history"');
    has(racksHdMine[1], "在线 (2)");
    has(racksHdMine[1], "近期历史 (2)");
    ok(!hMine.includes('data-colab-ended="colab-boss-ended-ok"'), "默认在线标签下不渲染历史列表");

    // 2b. 即使本地遗留折叠缓存，Colab 实例区仍保持常驻展开并可直接切换页签
    run(C, '(() => { const f = ST.get("cardOpen", {}); f["colab-racks:colab:boss"] = false; ST.set("cardOpen", f); render(false); })()');
    has(el(C, "view").innerHTML, '<section class="colab-racks-sec" data-colab-racks="colab:boss">', "遗留折叠缓存不得隐藏 Colab 实例区");
    run(C, 'colabPoolAct("racks-tab", {cpid: "colab:boss", tab: "history"})');
    has(el(C, "view").innerHTML, 'data-colab-ended="colab-boss-ended-ok"', "点击分段开关应切换到近期历史");

    // 3. 切换到「近期历史」后复用 .pracks 网格展示多张紧凑小卡片（顶：规格+徽章+CU，中：时间+原因+任务，底：项目+详情 ›）
    const hHist = el(C, "view").innerHTML;
    clean(hHist, "#1373 colab:boss 近期历史态");
    has(hHist, 'class="pracks colab-ended-list"', "近期历史应复用 .pracks 自适应网格容器");
    ok((hHist.match(/class="colab-ended-row link"/g) || []).length === 2, "colab:boss 近期历史应渲染 2 张卡片");
    ok((hHist.match(/class="colab-ended-hd"/g) || []).length === 2, "每张历史卡片应包含顶部标题栏");
    ok((hHist.match(/class="colab-ended-body sm mut"/g) || []).length === 2, "每张历史卡片应包含中部信息区");
    ok((hHist.match(/class="colab-ended-ft sm"/g) || []).length === 2, "每张历史卡片应包含底部项目与详情栏");
    has(hHist, 'class="colab-ended-proj mut" title="proj-a">proj-a</span>');
    has(hHist, 'class="colab-ended-go mut" aria-hidden="true">详情 ›</span>');
    has(hHist, 'class="colab-ended-reason" data-tip="空闲排空自动释卡">空闲排空自动释卡</div>');
    has(hHist, 'data-colab-ended="colab-boss-ended-ok"');
    has(hHist, 'data-drw="#/host-drw/colab-boss-ended-ok"');
    has(hHist, "A100 高内存");
    has(hHist, "空闲排空自动释卡");
    has(hHist, "完成 eval_sft_v3、eval_sft_v4");
    has(hHist, "约 27.5 CU");
    has(hHist, 'data-colab-ended="colab-boss-ended-lost"');
    has(hHist, "意外掉线");
    has(hHist, "实例被平台抢占断开");
    has(hHist, "中断：train_seed7");
    // 确认整卡及「详情 ›」内部无阻断冒泡的嵌套按钮或链接，点击均打开 hostDrawer
    const endedCardBlock = hHist.match(/<div class="colab-ended-row link"[\s\S]*?<span class="colab-ended-go[^>]*>详情 ›<\/span>\s*<\/div>\s*<\/div>/);
    ok(!!endedCardBlock && !/<(?:button|a)\b/.test(endedCardBlock[0]), "历史卡片内不应嵌套阻断整卡/详情点击的 button 或 a");
    const css = require("fs").readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(css, ".colab-ended-list { min-width: 0; }", "近期历史网格由 .pracks 统一控制，不应残留 flex column");
    has(css, ".colab-ended-row { display: flex; flex-direction: column;", "历史卡片应为纵向紧凑小卡");
    has(css, ".colab-ended-reason { display: -webkit-box; -webkit-line-clamp: 2;", "停止原因摘要应支持两行截断防溢出");
    has(css, ".colab-ended-ft { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto;", "历史卡片底栏应贴底对齐");
    has(css, ".colab-racks-sec { margin: 0;", "CSS 应定义常驻展开的 .colab-racks-sec");
    ok(!css.includes(".colab-racks-fold"), "CSS 中应删除废弃的 .colab-racks-fold");
    ok(!css.includes(".colab-racks-bar"), "CSS 中应删除废弃的 .colab-racks-bar");

    // 4. 点击历史实例复用 hostDrawer 的 ephemeral_ended 详情抽屉，且精简废话与孤立图标
    const drwHtml = drw(C, "#/host-drw/colab-boss-ended-ok");
    clean(drwHtml, "#1373 历史实例详情抽屉");
    has(drwHtml, "已结束的临时实例");
    ok(!drwHtml.includes("关掉的实例开不回来") && !drwHtml.includes("不再作为主机显示") && !drwHtml.includes("再要卡请重新申请") && !drwHtml.includes("ⓘ"), "抽屉已结束详情卡不应残留冗长提示或孤立 ⓘ");
    has(drwHtml, "空闲排空自动释卡");
    run(C, "closeDrw()");

    // 5. 无在线实例但有历史实例的池（colab:carol）常驻展开并默认落在「近期历史」标签（单卡也走 .pracks 网格，标题行不重复计数）
    const hShared = page(C, "#/colab/shared/colab%3Acarol");
    clean(hShared, "#1373 colab:carol 默认历史态");
    const racksSumShared = hShared.match(/<section class="colab-racks-sec" data-colab-racks="colab:carol">[\s\S]*?<div class="colab-racks-hd">([\s\S]*?)<\/div>\s*<div class="colab-racks-body">/);
    ok(!!racksSumShared, "colab:carol 应渲染常驻 colab-racks-sec 标题");
    ok(!racksSumShared[1].includes("在线 0 台") && !racksSumShared[1].includes("近期历史 1 台"), "标题行左栏不重复显示计数");
    has(racksSumShared[1], "在线 (0)");
    has(racksSumShared[1], "近期历史 (1)");
    has(hShared, 'class="pracks colab-ended-list"');
    has(hShared, 'data-colab-ended="colab-carol-ended-ok"');
    has(hShared, 'class="colab-ended-ft sm"');
    has(hShared, "完成 smoke_eval_1");
    has(hShared, "任务完成并释放");

    // 6. 共有算力池页不增加历史实例区；无历史实例时不显示切换栏；清缓存同步清理 COLAB_RACKS_TAB
    const CPool = mkCtx(ovSrc, structuredClone(OV), {hash: "#/pool", filename: "overview.js", me: meBoss});
    CPool.RR = RR;
    const hPool = page(CPool, "#/pool");
    ok(!hPool.includes("colab-ended-list") && !hPool.includes('data-tab="history"'), "共有算力池页不得渲染 Colab 历史实例区");

    run(C, 'colabClearPoolCache("colab:boss")');
    ok(run(C, 'COLAB_RACKS_TAB["colab:boss"] === undefined'), "colabClearPoolCache 应清理 COLAB_RACKS_TAB");

    // 7. 隐私与 XSS 边界：无可见历史实例时静默无噪声；恶意字段严格转义
    const privSnap = structuredClone(snap);
    privSnap.ephemeral_ended = [];
    const CPriv = mkCtx(ovSrc, privSnap, {hash: "#/colab/mine", filename: "overview.js", me: meBoss});
    CPriv.RR = RR;
    const hPriv = page(CPriv, "#/colab/mine");
    ok(!hPriv.includes('data-tab="history"') && !hPriv.includes("colab-ended-list") && !hPriv.includes("· 近期历史"), "无可见历史实例时不应显示近期历史切换与计数");

    const evilSnap = structuredClone(snap);
    evilSnap.ephemeral_ended.push({
      ...structuredClone(snap.ephemeral_ended.find(e => e.id === "colab-boss-ended-ok")),
      id: "colab-boss-evil",
      spec: "A100" + BAD,
      release_reason: "原因" + BAD,
      done: [{name: "job" + BAD, rc: "0"}],
      lost_jobs: [{id: "lost" + BAD}],
      released: false,
      error: "错" + BAD,
    });
    const CEvil = mkCtx(ovSrc, evilSnap, {hash: "#/colab/mine", filename: "overview.js", me: meBoss});
    CEvil.RR = RR;
    run(CEvil, 'colabPoolAct("racks-tab", {cpid: "colab:boss", tab: "history"})');
    clean(el(CEvil, "view").innerHTML, "#1373 恶意历史实例字段 XSS 转义");

    // 8. R1 P1 回归：ephEndedMeta 唯一投影确保 releasing / lost_jobs / released / 离线在 colabEndedListHtml、ephEndedRows 与 hostDrawer 完全一致
    const relEntry = {
      id: "colab-boss-releasing", label: "Colab A100 释卡中", project: "proj-a", ephemeral: true,
      colab_pool: "colab:boss", spec: "A100 高内存", accel: "A100", instance_id: "inst-boss-rel",
      started_at: snap.generated - 3600, down_at: snap.generated - 120,
      released: false, releasing: true, release_reason: null, error: null, lost_jobs: [], cu_rate: 11.77, done: [],
    };
    const relSnap = structuredClone(snap);
    relSnap.ephemeral_ended.push(relEntry);
    const CRel = mkCtx(ovSrc, relSnap, {hash: "#/colab/mine", filename: "overview.js", me: meBoss});
    CRel.RR = RR;
    const relMeta = run(CRel, 'ephEndedMeta(D.ephemeral_ended.find(e => e.id === "colab-boss-releasing"))');
    ok(relMeta.badgeCls === "b-warn" && relMeta.badgeLabel === "释卡待确认", "releasing 态徽标样式与文案必须统一");
    ok(relMeta.note === "释卡未确认，实例可能仍在计费，请核对 colab stop", "releasing 缺省原因必须统一为完整提示");
    run(CRel, 'colabPoolAct("racks-tab", {cpid: "colab:boss", tab: "history"})');
    const colabRelHtml = el(CRel, "view").innerHTML;
    const rowsRelHtml = run(CRel, 'ephEndedRows([D.ephemeral_ended.find(e => e.id === "colab-boss-releasing")], "hosts")');
    const drwRelHtml = drw(CRel, "#/host-drw/colab-boss-releasing");
    for (const [label, html] of [["Colab历史列表", colabRelHtml], ["ephEndedRows", rowsRelHtml], ["hostDrawer", drwRelHtml]]) {
      has(html, "释卡待确认", `${label} 应展示统一释卡待确认徽标`);
      has(html, "b-warn", `${label} 应使用统一 b-warn 徽标样式`);
      has(html, "释卡未确认，实例可能仍在计费，请核对 colab stop", `${label} 应展示完全一致的释卡未确认默认提示`);
    }
    const lostMeta = run(CRel, 'ephEndedMeta(D.ephemeral_ended.find(e => e.id === "colab-boss-ended-lost"))');
    ok(lostMeta.badgeCls === "b-bad" && lostMeta.badgeLabel === "意外掉线" && lostMeta.note === "实例被平台抢占断开", "lost_jobs 态投影应一致");
    const okMeta = run(CRel, 'ephEndedMeta(D.ephemeral_ended.find(e => e.id === "colab-boss-ended-ok"))');
    ok(okMeta.badgeLabel === "已释放" && okMeta.note === "空闲排空自动释卡", "released 态投影应一致");
  });

  t("overview", "#1374 多共享盘统一顶栏选项卡 + Google Drive 两区隔离与原地展开二级子目录", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const meBoss = {name: "boss", role: "admin", admin: true, write: true, entry: "lan", account: true, scopes: ["read", "admin"]};

    // 1. 有平台共享盘 + 有 Colab 池：顶栏展示「平台共享盘 | Google Drive」选项卡（复用 resourceTabs）
    const C = mkCtx(ovSrc, structuredClone(snap), {hash: "#/disk", filename: "overview.js", me: meBoss});
    C.RR = RR;
    const hDisk = page(C, "#/disk");
    clean(hDisk, "#1374 平台共享盘页");
    const topDisk = el(C, "top").innerHTML;
    has(topDisk, 'aria-label="存储类型"', "顶栏复用 resourceTabs");
    has(topDisk, 'href="#/disk" aria-current="page">平台共享盘', "平台共享盘选项卡激活");
    has(topDisk, 'href="#/disk/drive">Google Drive', "显示 Google Drive 选项卡");

    // 2. 切到 #/disk/drive：展示第一区「我的 Google Drive」（4 组）+ 第二区「共享给我的池目录」
    const hDrive = page(C, "#/disk/drive");
    clean(hDrive, "#1374 Google Drive 页");
    const topDrive = el(C, "top").innerHTML;
    has(topDrive, 'href="#/disk/drive" aria-current="page">Google Drive', "Google Drive 选项卡激活");
    has(hDrive, 'data-drive-zone="owner"', "渲染第一区我的 Google Drive");
    has(hDrive, 'data-storage-trend="1"', "第一区复用 storageTrendSvg 渲染 30 天走势");
    has(hDrive, "我的项目", "第一区包含我的项目组");
    has(hDrive, "池内成员占用", "第一区包含池内成员占用组");
    has(hDrive, "公共共享目录", "第一区包含公共共享目录组");
    has(hDrive, "Drive 其他文件", "第一区包含 Drive 其他文件组");
    has(hDrive, "已离池残留", "离池成员标出已离池残留状态");
    has(hDrive, 'data-drive-zone="shared"', "渲染第二区共享给我的池目录");
    has(hDrive, "Carol 协作 Colab 池", "第二区展示共享池名称");
    has(hDrive, "池主 carol", "第二区展示池主");
    has(hDrive, "我在此池的目录", "第二区分组一：我在此池的目录");
    has(hDrive, "池内公共目录", "第二区分组二：池内公共目录");

    // 3. 原地展开白名单二级子目录（绝不整行直跳项目页）+ 右侧轻小「项目 →」链接
    ok(!hDrive.includes('data-drive-sub="colab:boss:proj:proj-b"'), "默认折叠不展开二级子目录");
    ok(!/<tr[^>]*data-drive-exp="colab:boss:proj:proj-b"[^>]*data-go=/.test(hDrive), "项目行绝不整行直跳（不含 data-go）");
    has(hDrive, 'class="drive-proj-lnk sm nw" href="#/p/proj-b"', "右侧保留轻小项目跳转链接");
    run(C, 'driveDirToggle("colab:boss:proj:proj-b"); render("keep");');
    const hExp = el(C, "view").innerHTML;
    clean(hExp, "#1374 展开二级子目录");
    has(hExp, 'data-drive-sub="colab:boss:proj:proj-b"', "点击后原地展开 proj-b 二级子目录");
    has(hExp, "<code>checkpoints</code>", "显示白名单二级子目录 checkpoints");
    has(hExp, "<code>runs</code>", "显示白名单二级子目录 runs");
    ok(/<tr class="drive-sub-row" data-drive-sub="colab:boss:proj:proj-b">\s*<td class="drive-sub-name"><code>checkpoints<\/code><\/td>\s*<td class="dkb"><div class="row" style="flex-wrap:nowrap">[\s\S]*?bar-val w-dkg/.test(hExp),
      "二级子目录须直接渲染为同表 3 列并使用 td.dkb + bar-val w-dkg 与父行像素级垂直对齐");
    ok(run(C, "location.hash") === "#/disk/drive", "展开子目录不跳转路由");

    // 4. 第二区池内目录同样支持原地展开，且绝不泄露池主总配额
    run(C, 'driveDirToggle("colab:carol:sproj:proj-b"); render("keep");');
    const hExp2 = el(C, "view").innerHTML;
    has(hExp2, 'data-drive-sub="colab:carol:sproj:proj-b"', "第二区项目行支持原地展开");
    has(hExp2, "<code>eval</code>", "第二区展示二级子目录 eval");
    const sharedSec = hExp2.split('data-drive-pool="colab:carol"')[1] || "";
    ok(!sharedSec.includes("总盘已用") && !sharedSec.includes("打开 Drive 回收站"), "第二区绝不展示池主总配额与回收站清理按钮");

    // 5. 路由 #/disk/drive/<pool_id> 解析与 Colab 池卡片底部轻量一行摘要直达
    const hDeep = page(C, "#/disk/drive/colab%3Acarol");
    clean(hDeep, "#1374 直达指定池卡片");
    ok(run(C, 'route().kind === "disk" && route().tab === "drive" && route().id === "colab:carol"'), "正确解析 #/disk/drive/<pool_id>");
    const hColab = page(C, "#/colab/mine");
    clean(hColab, "#1374 Colab 池卡轻量 Drive 摘要");
    has(hColab, 'data-colab-drive-row="colab:boss"', "Colab 资源框内展示紧凑 Drive 行");
    has(hColab, 'data-drw="#/colab/drive/colab%3Aboss"', "Colab 资源框 Drive 行打开对应池独立抽屉");
    has(hColab, 'href="#/colab/drive/colab%3Aboss"', "Colab 资源框 Drive 行 href 与 CU 行同款");
    ok(!hColab.includes('data-colab-drive-strip='), "Colab 池卡已删除底部独立 Drive 横条");
    ok(!hColab.includes("按成员与公共目录占用分布"), "Colab 池卡已删除原重复大表");
    // #1725：从 #/colab/mine 打开 Drive 抽屉，验证可原地展开子目录且关闭回到原位
    page(C, "#/colab/drive/colab%3Aboss");
    const hOwnerDrw = el(C, "drwp").innerHTML;
    clean(hOwnerDrw, "#1725 池主 Drive 抽屉（含目录与回收站）");
    has(hOwnerDrw, 'data-drive-zone="owner"', "抽屉复用池主卡片");
    has(hOwnerDrw, "打开 Drive 回收站", "池主抽屉保留回收站清理入口");
    has(hOwnerDrw, 'href="#/disk/drive/colab%3Aboss"', "池主抽屉提供前往存储页次入口");
    ok(run(C, 'parseDrw("#/colab/drive/colab%3Aboss")?.drw?.k === "colabdrive"'), "正确解析 #/colab/drive/<pool_id>");
    run(C, 'closeDrw()');
    ok(run(C, "location.hash") === "#/colab/mine", "关闭抽屉后保留 #/colab/mine 原位不跳转");

    // 6. 仅成员视角（无个人池）：第一区不占版面、直接置顶第二区
    const memOnlySnap = structuredClone(snap);
    const sharedPool = structuredClone(snap.colab_pools[2]);
    sharedPool.my_drive = {state: "shared", webViewLink: "https://drive.google.com/drive/folders/demo123"};
    memOnlySnap.colab_pools = [sharedPool];
    memOnlySnap.my_colab = null;
    const CMem = mkCtx(ovSrc, memOnlySnap, {hash: "#/disk/drive", filename: "overview.js", me: {name: "amy", role: "user", write: true, entry: "lan", account: true, own: ["proj-b"]}});
    CMem.RR = RR;
    const hMem = page(CMem, "#/disk/drive");
    clean(hMem, "#1374 仅成员视角置顶第二区");
    ok(!hMem.includes('data-drive-zone="owner"'), "未开个人池时不渲染第一区");
    has(hMem, 'data-drive-zone="shared"', "直接置顶第二区共享给我的池目录");
    // #1725：成员视角从 Colab 池页打开 Drive 抽屉（复用 driveSharedCard + 打开 Drive + 已共享徽标 + 无池主配额/回收站）
    page(CMem, "#/colab/shared/colab%3Acarol");
    page(CMem, "#/colab/drive/colab%3Acarol");
    const hMemDrw = el(CMem, "drwp").innerHTML;
    clean(hMemDrw, "#1725 成员视角 Drive 抽屉");
    has(hMemDrw, "Drive 明细", "成员抽屉标题应为 Drive 明细");
    has(hMemDrw, 'data-drive-zone="shared"', "成员抽屉复用 driveSharedCard");
    has(hMemDrw, 'data-share-state="shared"', "成员抽屉展示已共享状态徽标");
    has(hMemDrw, 'href="https://drive.google.com/drive/folders/demo123"', "成员抽屉提供打开 Drive 链接");
    has(hMemDrw, 'href="#/disk/drive/colab%3Acarol"', "成员抽屉提供前往存储页次入口");
    ok(!hMemDrw.includes(">查看池 →</a>"), "成员抽屉不再重复渲染查看池 → 按钮");
    ok(!hMemDrw.includes("总盘已用") && !hMemDrw.includes("打开 Drive 回收站"), "成员抽屉绝不展示池主配额与回收站清理按钮");
    run(CMem, "closeDrw()");
    ok(run(CMem, "location.hash") === "#/colab/shared/colab%3Acarol", "关闭成员 Drive 抽屉后回到原共享池页");

    // 7. 无任何 Colab 池时不显冗余选项卡
    const noCbSnap = structuredClone(snap);
    noCbSnap.colab_pools = [];
    noCbSnap.my_colab = null;
    noCbSnap.hosts = (noCbSnap.hosts || []).filter(h => !h.ephemeral);
    const CNoCb = mkCtx(ovSrc, noCbSnap, {hash: "#/disk", filename: "overview.js", me: meBoss});
    CNoCb.RR = RR;
    page(CNoCb, "#/disk");
    ok(!el(CNoCb, "top").innerHTML.includes('aria-label="共享盘类型"'), "无 Colab 池时不显示冗余选项卡");

    // 8. XSS 转义门禁：恶意目录名、子目录名、池名与池主名必须转义
    const xssSnap = structuredClone(snap);
    xssSnap.colab_pools = [{
      ...structuredClone(snap.colab_pools[2]),
      pool_id: "colab:evil",
      owner: '<img src=x onerror=alert(1)>',
      label: '<script>alert(1)</script>',
      drive_storage: {
        space_low: true,
        projects: [{name: '<svg onload=alert(1)>', bytes: 1024 * 1024, files: 1, subdirs: [{name: '<b>sub</b>', bytes: 512 * 1024, files: 1}]}],
        shared_dirs: [],
      },
    }];
    const CXss = mkCtx(ovSrc, xssSnap, {hash: "#/disk/drive", filename: "overview.js", me: meBoss});
    CXss.RR = RR;
    page(CXss, "#/disk/drive");
    run(CXss, 'driveDirToggle("colab:evil:sproj:<svg onload=alert(1)>"); render("keep");');
    const hXss = el(CXss, "view").innerHTML;
    ok(!hXss.includes("<script>alert(1)</script>") && !hXss.includes("<svg onload=alert(1)>") && !hXss.includes("<img src=x"), "恶意字段必须完整 HTML 转义");
    has(hXss, "&lt;b&gt;sub&lt;/b&gt;", "二级子目录名必须转义");

    // 9. Codex R1 P2 回归：最新已用 30 GiB < 旧目录明细 60 GiB（总盘 100 GiB）时，总占用条须按 30% 等比缩放并提示刷新明细
    const GIB_B = 1073741824;
    const staleSnap = structuredClone(snap);
    staleSnap.colab_pools = [{
      ...structuredClone(snap.colab_pools[0]),
      drive_storage: {
        total_bytes: 100 * GIB_B,
        used_bytes: 30 * GIB_B,
        projects_bytes: 40 * GIB_B,
        members_bytes: 15 * GIB_B,
        shared_bytes: 5 * GIB_B,
        trash_bytes: 0,
        other_bytes: 0,
        space_low: false,
        history: [],
        projects: [{name: "proj-b", bytes: 40 * GIB_B, files: 10, subdirs: []}],
        members: [{user: "amy", bytes: 15 * GIB_B, in_pool: true}],
        shared_dirs: [{name: "datasets", bytes: 5 * GIB_B, files: 5, subdirs: []}],
      },
    }];
    const CStale = mkCtx(ovSrc, staleSnap, {hash: "#/disk/drive", filename: "overview.js", me: meBoss});
    CStale.RR = RR;
    const hStale = page(CStale, "#/disk/drive");
    clean(hStale, "#1374 R1 P2 过期目录统计缩放");
    has(hStale, "已用 30%", "最新已用 30 GiB 应显示已用 30%");
    has(hStale, "总占用条已按最新占比缩放", "旧扫描大于最新活跃占用时应提示目录明细待刷新");
    const staleBarM = /class="bar big"[^>]*><span class="bar-fill" style="width:([\d.]+)%"/.exec(hStale);
    ok(staleBarM && Math.abs(Number(staleBarM[1]) - 30) < 0.3, `总占用条宽应缩放对齐 30%，实际：${staleBarM && staleBarM[1]}`);
  });

  t("overview", "#1398 已配置 Colab 池短暂离线或自动升级时不重弹「② 首次安装引导卡」且不误锁步骤 ③", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const now = snap.generated || 1700000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const basePool = {
      ...structuredClone(snap.colab_pools[0]),
      pool_id: "colab:boss", owner: "boss", is_owner: true,
      provider_online: false, provider_status: "offline", provider_frozen: false, lease_frozen: false,
      supply_alert: null, rescue_count: 0,
      drive_share_protocol: 1, drive_share_ready: true, drive_scope_level: "full", drive_setup_code: "ready",
      sync_protocol: 1, drive_sync_ready: true, drive_checked_at: now - 60,
      provider_info: {
        online: false, reconciled: false, configured: true, last_seen: now - 25,
        guard_version: 1, sessions_complete: true,
        drive_share_protocol: 1, drive_share_ready: true, drive_scope_level: "full", drive_setup_code: "ready",
        sync_protocol: 1, drive_sync_ready: true, drive_checked_at: now - 60,
      },
    };
    const C = mkCtx(ovSrc, {...structuredClone(snap), colab_pools: [basePool]}, {hash: "#/colab", filename: "overview.js", me: bossMe});
    C.RR = RR;

    // 1. 已配置且 4 步均完成的池在短暂离线/升级窗口内：step2 保持完成、allDone=true、不重弹首次安装引导卡
    ok(run(C, "colabProviderEverConnected(D.colab_pools[0])") === true, "曾成功连入（last_seen > 0）的池短暂离线时 colabProviderEverConnected 须为 true");
    const hBriefOff = page(C, "#/colab");
    clean(hBriefOff, "#1398 已配置池短暂离线");
    ok(!hBriefOff.includes('data-colab-onboard="colab:boss"'), "已配置就绪池短暂离线时不得重弹池主上手引导卡");
    ok(!hBriefOff.includes("复制给 AI 自动接入"), "已配置就绪池短暂离线时不得重弹首次安装按钮");

    // 2. 已配置但步骤 ③（云盘全自动同步）尚未完成的池短暂离线：step2 仍打勾且提示正在重连，不锁死步骤 ③
    const partialOff = {
      ...structuredClone(basePool),
      drive_scope_level: "app_only", drive_sync_ready: false,
      provider_info: {...basePool.provider_info, drive_scope_level: "app_only", drive_sync_ready: false},
    };
    const stepMeta = run(C, `colabOwnerSteps("colab:boss", ${JSON.stringify(partialOff)}, {liveEntries: [], isEmptyGuide: false})`);
    ok(stepMeta.steps[1].ok === true, "已配置池短暂离线时步骤 ② 应保持已完成");
    ok(!stepMeta.steps[1].acts, "已配置池短暂离线时步骤 ② 不应展示首次安装按钮");
    has(stepMeta.steps[1].desc, "短暂离线或正在重连", "已配置池短暂离线时步骤 ② 描述应准确提示短暂离线而非误称在线");
    ok(stepMeta.steps[2].locked === false, "已配置池短暂离线时步骤 ③ 不应被误锁退回首次引导态");
    has(stepMeta.steps[2].acts, "复制给 AI 自动处理", "步骤 ③ 应保留云盘同步处理入口");

    // 3. 仅签发供给端令牌（configured=true）但从未上线（online=false, last_seen=null）：不得提前跳过步骤 ②，须继续展示首次安装引导
    const tokenOnlyPool = {
      ...structuredClone(basePool),
      drive_share_protocol: 0, drive_share_ready: false, drive_scope_level: "none", drive_setup_code: "setup_required",
      drive_sync_ready: false, drive_checked_at: 0,
      provider_info: {online: false, reconciled: false, configured: true, last_seen: null, guard_version: null, drive_checked_at: 0, drive_share_protocol: 0},
    };
    ok(run(C, `colabProviderEverConnected(${JSON.stringify(tokenOnlyPool)})`) === false, "仅发令牌但从未上线的池 colabProviderEverConnected 须为 false");
    ok(run(C, `colabPoolIsUsable(${JSON.stringify(tokenOnlyPool)})`) === true, "仅发令牌的池仍保持非空壳可用池以承载引导卡");
    const tokenOnlySteps = run(C, `colabOwnerSteps("colab:boss", ${JSON.stringify(tokenOnlyPool)}, {liveEntries: [], isEmptyGuide: false})`);
    ok(tokenOnlySteps.steps[1].ok === false, "仅发令牌但从未上线的池步骤 ② 须保持未完成");
    has(tokenOnlySteps.steps[1].acts, "复制给 AI 自动接入", "仅发令牌但从未上线的池须继续展示首次安装引导按钮");
    const CTokenOnly = mkCtx(ovSrc, {...structuredClone(snap), colab_pools: [tokenOnlyPool]}, {hash: "#/colab", filename: "overview.js", me: bossMe});
    CTokenOnly.RR = RR;
    const hTokenOnly = page(CTokenOnly, "#/colab");
    has(hTokenOnly, 'data-colab-onboard="colab:boss"', "仅发令牌未上线时整页须展示池主上手引导卡");
    has(hTokenOnly, "复制给 AI 自动接入", "仅发令牌未上线时整页须展示步骤 ② 首次安装按钮");

    // 4. 从未接通过的新池或已撤销令牌的池：继续展示完整「② 接通本机供给端」首次安装引导
    const freshPool = {
      ...structuredClone(tokenOnlyPool),
      provider_info: {online: false, reconciled: false, configured: false, last_seen: null, guard_version: null, drive_checked_at: 0, drive_share_protocol: 0},
    };
    ok(run(C, `colabProviderEverConnected(${JSON.stringify(freshPool)})`) === false, "从未接入或已撤销令牌的池 colabProviderEverConnected 须为 false");
    const freshSteps = run(C, `colabOwnerSteps("colab:boss", ${JSON.stringify(freshPool)}, {liveEntries: [], isEmptyGuide: false})`);
    ok(freshSteps.steps[1].ok === false, "从未接入的新池步骤 ② 须保持未完成");
    has(freshSteps.steps[1].acts, "复制给 AI 自动接入", "从未接入的新池须继续展示首次安装引导按钮");
    ok(freshSteps.steps[2].locked === true, "从未接入的新池步骤 ③ 须保持待接通锁定态");
  });

  t("overview", "#1412 Colab 启动中托管实例不误标旧实例无离线兜底", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const now = snap.generated || 1700000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const renderPool = (providerInfo, warmCards) => {
      const pool = {
        ...structuredClone(snap.colab_pools[0]),
        pool_id: "colab:boss", owner: "boss", is_owner: true,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        supply_alert: null, rescue_count: 0,
        provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5, sessions_complete: true, ...providerInfo},
        warm_cards: warmCards,
        warm_cards_count: warmCards.length,
      };
      const C = mkCtx(ovSrc, {...structuredClone(snap), hosts: [], colab_pools: [pool]}, {hash: "#/colab", filename: "overview.js", me: bossMe});
      C.RR = RR;
      const html = page(C, "#/colab");
      clean(html, "#1412 colab launching guard_version");
      return html.slice(html.indexOf('data-colab-pool="colab:boss"'));
    };

    // 1. 启动中（launching / start_pending, guard_version: null）+ 供给端 guard_version: 1 -> 不误标「旧实例无离线兜底」且不虚报「离线保护已启用」
    const hLaunchingOk = renderPool({guard_version: 1}, [
      {host_id: "colab-launch-1", session_name: "labmon-launch-1", accel: "T4", state: "launching", guard_version: null, project: "p1", job_name: "j1"},
      {host_id: "colab-pend-1", session_name: "labmon-pend-1", accel: "T4", state: "start_pending", guard_version: null, project: "p1", job_name: "j2"},
    ]);
    ok(!hLaunchingOk.includes("旧实例无离线兜底"), "新供给端拉起的启动中实例不应误标「旧实例无离线兜底」");
    ok(!hLaunchingOk.includes("离线保护已启用"), "未上报 guard_version>=1 的启动中实例不得虚报「离线保护已启用」");

    // 2. 启动中（launching, guard_version: null）+ 老供给端（guard_version: 0 或缺失）-> 仍显示「旧实例无离线兜底」
    const hLaunchingOld0 = renderPool({guard_version: 0}, [
      {host_id: "colab-launch-old0", session_name: "labmon-launch-old0", accel: "T4", state: "launching", guard_version: null, project: "p1", job_name: "j1"},
    ]);
    has(hLaunchingOld0, "旧实例无离线兜底", "老供给端 guard_version=0 时启动中实例应保留「旧实例无离线兜底」提示");
    const hLaunchingMissing = renderPool({}, [
      {host_id: "colab-launch-oldm", session_name: "labmon-launch-oldm", accel: "T4", state: "launching", guard_version: null, project: "p1", job_name: "j1"},
    ]);
    has(hLaunchingMissing, "旧实例无离线兜底", "供给端缺失 guard_version 时启动中实例应保留「旧实例无离线兜底」提示");

    // 3. 已运行/空闲（busy / warm_idle, guard_version: null）+ 供给端 guard_version: 1 -> 仍显示「旧实例无离线兜底」
    const hBusyOld = renderPool({guard_version: 1}, [
      {host_id: "colab-busy-old", session_name: "labmon-busy-old", accel: "T4", state: "busy", guard_version: null, project: "p1", job_name: "j1"},
    ]);
    has(hBusyOld, "旧实例无离线兜底", "已运行但 guard_version=null 的旧实例仍应显示「旧实例无离线兜底」");
    const hIdleOld = renderPool({guard_version: 1}, [
      {host_id: "colab-idle-old", session_name: "labmon-idle-old", accel: "T4", state: "warm_idle", guard_version: null},
    ]);
    has(hIdleOld, "旧实例无离线兜底", "空闲热卡但 guard_version=null 的旧实例仍应显示「旧实例无离线兜底」");

    // 4. guard_version: 1 -> 正常显示「离线保护已启用」
    const hGuarded = renderPool({guard_version: 1}, [
      {host_id: "colab-guarded", session_name: "labmon-guarded", accel: "T4", state: "busy", guard_version: 1, project: "p1", job_name: "j1"},
    ]);
    has(hGuarded, "离线保护已启用", "guard_version>=1 的托管实例应正常显示「离线保护已启用」");
    ok(!hGuarded.includes("旧实例无离线兜底"), "guard_version>=1 的托管实例不应显示「旧实例无离线兜底」");
  });

  t("overview", "#1416 Colab 热卡 draining_release 不误报抢救、expired 优先于 rescuing、真实抢救保持保护", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const now = snap.generated || 1700000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const renderCards = warmCards => {
      const pool = {
        ...structuredClone(snap.colab_pools[0]),
        pool_id: "colab:boss", owner: "boss", is_owner: true,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        supply_alert: null, rescue_count: 0, grab_attention: null,
        provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5, sessions_complete: true, guard_version: 1},
        warm_cards: warmCards.map(c => ({actions: {release: blocked("暂缓释放")}, ...c})),
        warm_cards_count: warmCards.length,
      };
      const C = mkCtx(ovSrc, {...structuredClone(snap), hosts: [], colab_pools: [pool]}, {hash: "#/colab", filename: "overview.js", me: bossMe});
      C.RR = RR;
      const html = page(C, "#/colab");
      clean(html, "#1416 colab draining/expired/rescuing");
      const cardStart = html.indexOf('<div class="prc">');
      return cardStart >= 0 ? html.slice(cardStart) : html.slice(html.indexOf('data-colab-pool="colab:boss"'));
    };

    // 1. 正常主动释卡 draining_release + active + finalizing（无 rescue_until）：不标红、不误报结果抢救中、保持禁用保护
    const hDrainFin = renderCards([
      {host_id: "colab-drain-fin", session_name: "labmon-drain-fin", accel: "T4", state: "draining_release",
       guard_version: 1, guard_state: "active", result_state: "pending", drive_stage: "finalizing",
       project: "proj-a", jobs_name: "jobs.txt", job_name: "job1", attempt_id: "att-1"},
    ]);
    has(hDrainFin, 'data-colab-drive-stage="finalizing"', "draining_release + finalizing 应显示正常收尾校验中阶段");
    has(hDrainFin, "收尾校验中");
    has(hDrainFin, 'class="btn mini-btn" disabled', "draining_release 按钮应保持禁用保护且不标红");
    has(hDrainFin, ">等待收尾</button>", "draining_release 按钮文案应为等待收尾");
    ok(!hDrainFin.includes("结果抢救中"), "正常 draining_release 绝不可误报红色结果抢救中");
    ok(!hDrainFin.includes("抢救保护中"), "正常 draining_release 绝不可显示抢救保护中");
    ok(!hDrainFin.includes('data-cgrab-lbl="剩余抢救"') && !hDrainFin.includes("data-cgrab-cd="), "正常 draining_release 不得露出抢救倒计时");
    ok(!hDrainFin.includes("colab-guard-item is-bad"), "正常 draining_release 不得标红 guard 提示");
    ok(!hDrainFin.includes("background:var(--bad)"), "正常 draining_release 圆点不得标红");

    // 1b. 无 drive_stage 的普通 draining_release：回退黄色「等待收尾」徽标
    const hDrainPlain = renderCards([
      {host_id: "colab-drain-plain", session_name: "labmon-drain-plain", accel: "T4", state: "draining_release",
       guard_version: 1, guard_state: "active", result_state: "pending"},
    ]);
    has(hDrainPlain, '<span class="badge b-warn tag-sm">等待收尾</span>', "无 drive_stage 的 draining_release 应显示黄色等待收尾徽标");
    ok(!hDrainPlain.includes("结果抢救中"), "无 drive_stage 的 draining_release 也不得误报结果抢救中");

    // 2. drive_stage=expired 且残留 rescue_until / guard_state=rescuing：交付未确认优先，不被结果抢救中覆盖
    const retained = renderCards([
      {host_id: "held", session_name: "held", state: "warm_idle", result_retained: true,
       idle_since: now - 20, idle_release_s: 60, disk_block: "low"},
    ]);
    has(retained, "磁盘余量不足，暂停派单");
    has(retained, "本地保留未交付结果");
    ok(!retained.includes('data-cp-act="release-warm"'), "保留结果禁止普通释卡");
    has(renderCards([{host_id: "unknown", state: "busy", disk_block: "unknown"}]), "磁盘余量未知");

    const hExpired = renderCards([
      {host_id: "colab-exp", session_name: "labmon-exp", accel: "A100", state: "draining_release",
       guard_version: 1, guard_state: "rescuing", result_state: "failed", drive_stage: "expired",
       rescue_until: now + 600, rescue_hard_until: now + 900},
    ]);
    has(hExpired, '<span class="badge b-bad tag-sm"', "expired 应显示红色徽标");
    has(hExpired, ">交付未确认</span>", "expired 应优先显示交付未确认");
    has(hExpired, 'class="btn mini-btn dz" disabled', "expired 应保持禁用保护按钮");
    has(hExpired, "colab-guard-item is-bad", "expired 应保留红色未确认提示");
    ok(!hExpired.includes("结果抢救中"), "expired 绝不可被残留抢救字段覆盖为结果抢救中");
    ok(!hExpired.includes("抢救保护中"), "expired 按钮不应显示抢救保护中");
    ok(!hExpired.includes('data-cgrab-lbl="剩余抢救"') && !hExpired.includes("data-cgrab-cd="), "expired 不应再显示抢救倒计时");

    // 3. 真实抢救（guard_state=rescuing / drive_stage=rescuing + rescue_until）：仍正常显示红色结果抢救中、倒计时与抢救保护中
    const hRescue = renderCards([
      {host_id: "colab-res", session_name: "labmon-res", accel: "A100", state: "draining_release",
       guard_version: 1, guard_state: "rescuing", result_state: "failed", drive_stage: "rescuing",
       rescue_until: now + 600, rescue_hard_until: now + 900},
    ]);
    has(hRescue, '<span class="badge b-bad tag-sm">结果抢救中</span>', "真实抢救应显示红色结果抢救中徽标");
    has(hRescue, 'class="btn mini-btn dz" disabled', "真实抢救应显示红色禁用保护按钮");
    has(hRescue, ">抢救保护中</button>", "真实抢救按钮应为抢救保护中");
    has(hRescue, 'data-cgrab-lbl="剩余抢救"', "真实抢救应展示剩余抢救倒计时");
    has(hRescue, "colab-guard-item is-bad", "真实抢救应展示红色抢救原因");
  });

  t("overview", "#1990 Colab 热卡 resetting/rescuing 非空闲警示与池主/成员/非池主管理员只读视角", () => {
    const snap = structuredClone(J("overview_colab.json"));
    const now = snap.generated || 1700000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const memMe = {name: "amy", role: "user", role_name: "成员", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: ["proj-b"], hosts: [], scopes: ["read", "project"]};
    const gpus = [{used: 0, total: 16384, util: 0}];
    const renderCards = (warmCards, {isOwner, me}) => {
      const pool = {
        ...structuredClone(snap.colab_pools[0]),
        pool_id: "colab:boss", owner: "boss", is_owner: isOwner,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        supply_alert: null, rescue_count: 0, grab_attention: null,
        provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5, sessions_complete: true, guard_version: 1},
        warm_cards: warmCards.map(c => ({actions: isOwner ? {release: blocked("暂缓释放")} : {}, ...c})), warm_cards_count: warmCards.length,
      };
      const C = mkCtx(ovSrc, {...structuredClone(snap), hosts: [], colab_pools: [pool]}, {hash: "#/colab", filename: "overview.js", me});
      C.RR = RR;
      const html = page(C, "#/colab");
      clean(html, "#1990 colab resetting/rescuing");
      return html.slice(html.indexOf('<div class="prc">'));
    };

    const hOwnRst = renderCards([{host_id: "c-rst", session_name: "s-rst", accel: "T4", state: "resetting", metrics: {gpus}}], {isOwner: true, me: bossMe});
    has(hOwnRst, '<span class="badge b-warn tag-sm">环境重置中</span>');
    has(hOwnRst, 'class="pslot hold"');
    has(hOwnRst, "暂不接新单");
    has(hOwnRst, 'class="btn mini-btn" disabled');
    has(hOwnRst, "background:var(--warn)");
    ok(!hOwnRst.includes("热卡待命") && !hOwnRst.includes("pslot free") && !hOwnRst.includes(">在线</span>"), "resetting 不可误显示为绿框热卡待命或普通在线");
    ok(!hOwnRst.includes("尚未确认池内运行任务身份"), "resetting 禁用按钮文案不应误导为未知任务");

    const hOwnRstNoGpu = renderCards([{host_id: "c-rst2", session_name: "s-rst2", accel: "T4", state: "resetting"}], {isOwner: true, me: bossMe});
    has(hOwnRstNoGpu, "环境重置中 · 暂不接新单");
    ok(!hOwnRstNoGpu.includes("等待主机上报") && !hOwnRstNoGpu.includes("热卡待命"));

    const hMemRst = renderCards([{host_id: "c-rst", session_name: "s-rst", accel: "T4", state: "resetting", metrics: {gpus}}], {isOwner: false, me: memMe});
    has(hMemRst, '<span class="badge b-warn tag-sm">环境重置中</span>');
    has(hMemRst, 'class="pslot hold"');
    has(hMemRst, "暂不接新单");
    ok(!hMemRst.includes("热卡待命") && !hMemRst.includes("pslot free") && !hMemRst.includes(">在线</span>"));
    ok(!hMemRst.includes('<div class="prc-acts">'), "非池主成员视角不可展示抢救或释放操作按钮");

    for (const viewer of [memMe, bossMe]) {
      const hMemRsc = renderCards([{host_id: "c-rsc", session_name: "s-rsc", accel: "A100", state: "resetting", rescuing: true, rescue_eta: now + 600, metrics: {gpus}}], {isOwner: false, me: viewer});
      has(hMemRsc, '<span class="badge b-bad tag-sm">结果抢救中</span>');
      has(hMemRsc, 'class="pslot hold bad"');
      has(hMemRsc, "暂不接新单");
      has(hMemRsc, 'data-cgrab-lbl="剩余抢救"');
      has(hMemRsc, "background:var(--bad)");
      ok(!hMemRsc.includes("热卡待命") && !hMemRsc.includes("pslot free") && !hMemRsc.includes("data-colab-drive-stage="));
      ok(!hMemRsc.includes('<div class="prc-acts">'), "非池主视角不可展示抢救操作按钮");
    }

    const hMemExp = renderCards([{host_id: "c-exp", session_name: "s-exp", accel: "L4", state: "draining_release", delivery_unconfirmed: true, metrics: {gpus}}], {isOwner: false, me: memMe});
    has(hMemExp, '<span class="badge b-bad tag-sm"');
    has(hMemExp, ">交付未确认</span>");
    has(hMemExp, 'class="pslot hold bad"');
    has(hMemExp, "暂不接新单");
    ok(!hMemExp.includes("结果抢救中") && !hMemExp.includes("热卡待命") && !hMemExp.includes('<div class="prc-acts">'));

    // #737: 他人单槽忙碌卡不误画绿框空闲；stopping/running/launching/reconcile_hold 状态徽标与黄灯；非池主 supply_block
    const hMemBusy = renderCards([{host_id: "c-busy", session_name: "s-busy", accel: "T4", state: "busy", project: null, job_name: null, metrics: {gpus}}], {isOwner: false, me: memMe});
    has(hMemBusy, '<span class="badge b-acc tag-sm">运行中</span>');
    has(hMemBusy, 'class="pslot other"');
    has(hMemBusy, "成员占用");
    ok(!hMemBusy.includes("pslot free") && !hMemBusy.includes(">空闲</span>"));

    for (const [st, bdg] of [["running", "运行中"], ["stopping", "停止中"], ["launching", "启动中"], ["reconcile_hold", "确认中"]]) {
      const hSt = renderCards([{host_id: `c-${st}`, session_name: `s-${st}`, accel: "T4", state: st, metrics: {gpus}}], {isOwner: false, me: memMe});
      has(hSt, `${bdg}</span>`);
      has(hSt, st === "running" ? "background:var(--ok)" : "background:var(--warn)");
      ok(!hSt.includes(">在线</span>"));
    }

    const pBlk = {pool_id: "colab:boss", is_owner: false, provider_online: true, provider_status: "online", supply_block: "rescuing"};
    const CBlk = mkCtx(ovSrc, {...structuredClone(snap), hosts: [], colab_pools: [{...structuredClone(snap.colab_pools[0]), ...pBlk}]}, {hash: "#/colab", filename: "overview.js", me: memMe});
    const smBlk = run(CBlk, `colabSupplyMeta(${JSON.stringify(pBlk)}, ${now})`);
    ok(smBlk.kind === "rescuing" && smBlk.level === "warn" && smBlk.showBanner === true && smBlk.attention === false && smBlk.blocked === false);
    const hBlk = page(CBlk, "#/colab");
    has(hBlk, 'data-colab-supply="colab:boss" data-supply-kind="rescuing"');
    has(hBlk, "其余可用实例不受影响");
    ok(!hBlk.includes("暂停派单"));
  });

  // #1420/#1426 Colab 池卡片顶栏外置成员与邀请一级入口 + 独立成员与邀请抽屉拆分
  ta("overview", "#1420/#1426 Colab 池卡顶栏外置成员与邀请入口及独立成员抽屉拆分", async () => {
    const snap = {
      generated: 1700000100,
      hosts: [],
      projects: [],
      alerts: [],
      colors: {},
      colab_pools: [
        {
          pool_id: "colab:solo",
          actions: ownerActions(), viewer_role: "owner",
          owner: "solo",
          label: "solo 的 Colab 池",
          members: ["solo"],
          shared: false,
          is_owner: true,
          pending_invites_count: 0,
          provider_online: true,
          provider_info: {configured: true, online: true},
          balance: 40,
          max_concurrent: 2,
          effective_cap: 2,
          member_weights: {solo: 1},
          member_cu_7d: {solo: 0},
          warm_cards: [],
          waiting: [],
          waiting_total: 0,
          grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
          member_stats: [{user: "solo", role: "owner", cu_total: 0, running: 0, queued: 0}],
        },
        {
          pool_id: "colab:team",
          actions: ownerActions(),
          owner: "solo",
          label: "团队共享 Colab 池",
          members: ["solo", "member1"],
          shared: true,
          is_owner: true,
          pending_invites_count: 0,
          provider_online: true,
          provider_info: {configured: true, online: true},
          balance: 80,
          max_concurrent: 3,
          effective_cap: 3,
          member_weights: {solo: 1, member1: 1},
          member_cu_7d: {solo: 0, member1: 0},
          warm_cards: [],
          waiting: [],
          waiting_total: 0,
          grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
          member_stats: [
            {user: "solo", role: "owner", cu_total: 0, running: 0, queued: 0},
            {user: "member1", role: "member", cu_total: 0, running: 0, queued: 0},
          ],
        },
        {
          pool_id: "colab:peer",
          owner: "peer",
          label: "peer 的共享池",
          members: ["peer", "solo"],
          shared: true,
          is_owner: false,
          provider_online: true,
          provider_info: {configured: true, online: true},
          balance: 60,
          max_concurrent: 2,
          effective_cap: 2,
          member_weights: {peer: 1, solo: 1},
          member_cu_7d: {peer: 0, solo: 0},
          warm_cards: [],
          waiting: [],
          waiting_total: 0,
          grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
          member_stats: [
            {user: "peer", role: "owner", cu_total: 0, running: 0, queued: 0},
            {user: "solo", role: "member", cu_total: 0, running: 0, queued: 0},
          ],
        },
      ],
    };
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js"});
    run(C, 'ME = {name: "solo", account: "solo", admin: false, write: true};');
    const usersIco = run(C, 'icon("users")');
    const zapIco = run(C, 'icon("zap")');

    // 1. 池主单人池（无待接受邀请/撤权记录）：显示「邀请成员」，排在「抢卡策略」左侧
    const hSolo = page(C, "#/colab/mine/colab%3Asolo");
    const soloActs = (hSolo.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    has(soloActs, `data-drw="#/colab/edit/colab%3Asolo/members"`, "单人池一级入口应直达 #/colab/edit/<pid>/members");
    has(soloActs, `${usersIco}邀请成员</button>`, "单人池且无待处理邀请/撤权时按钮文案应为「邀请成员」");
    has(soloActs, `${zapIco}抢卡策略</button>`, "「抢卡策略」按钮应保留");
    ok(soloActs.indexOf(">邀请成员<") >= 0 && soloActs.indexOf(">抢卡策略<") > soloActs.indexOf(">邀请成员<"),
      "「邀请成员」应位于「抢卡策略」左侧");

    // 2. 池主单人池存在待接受邀请或离池撤权记录：文案自动切为「成员」并附轻量提示
    run(C, 'D.colab_pools[0].pending_invites_count = 2; render(false);');
    const soloPendActs = (el(C, "view").innerHTML.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    has(soloPendActs, `${usersIco}成员</button>`, "存在待接受邀请时按钮文案应切为「成员」");
    has(soloPendActs, "有 2 条待接受邀请", "待接受邀请时应带克制提示");
    run(C, 'D.colab_pools[0].pending_invites_count = 0; D.colab_pools[0].revocations_count = 1; render(false);');
    const soloRevActs = (el(C, "view").innerHTML.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    has(soloRevActs, `${usersIco}成员</button>`, "存在离池撤权记录时按钮文案应切为「成员」");
    has(soloRevActs, "有 1 条撤权记录", "存在撤权记录时应带克制提示");
    run(C, 'D.colab_pools[0].revocations_count = 0; render(false);');

    // 3. 池主多人池：显示「成员」
    const hTeam = page(C, "#/colab/mine/colab%3Ateam");
    const teamActs = (hTeam.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    has(teamActs, `data-drw="#/colab/edit/colab%3Ateam/members"`, "多人池一级入口应直达 #/colab/edit/<pid>/members");
    has(teamActs, `${usersIco}成员</button>`, "多人池按钮文案应为「成员」");
    ok(!teamActs.includes(">邀请成员<"), "多人池不应显示「邀请成员」");
    ok(teamActs.indexOf(">成员<") >= 0 && teamActs.indexOf(">抢卡策略<") > teamActs.indexOf(">成员<"),
      "「成员」应位于「抢卡策略」左侧");

    // 4. 非池主普通成员视图：外露「抢卡策略 + 更多 ▾」；非池主管理员视图：外露「成员 + 抢卡策略 + 更多 ▾」
    const hPeer = page(C, "#/colab/shared/colab%3Apeer");
    const peerActs = (hPeer.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    has(peerActs, `${zapIco}抢卡策略</button>`, "普通成员视图应外露「抢卡策略」");
    has(peerActs, 'data-popmenu="colab-pool-more"', "普通成员视图应保留「更多 ▾」");
    ok(!peerActs.includes(">邀请成员<") && !peerActs.includes(">成员<"),
      `普通成员不得显示「成员/邀请成员」按钮：${peerActs}`);
    run(C, 'ME = {name: "peer_adm", account: "peer_adm", role: "admin", admin: true, write: true, scopes: ["read", "project", "admin"]}; render(false);');
    const peerAdmActs = (el(C, "view").innerHTML.match(/<span class="colab-top-acts">([\s\S]*?)<\/span>/) || [])[1] || "";
    ok(!peerAdmActs.includes(">成员<"), `非池主管理员不得外露「成员」管理按钮（#1750 PR-1/PR-2）：${peerAdmActs}`);
    has(peerAdmActs, `${zapIco}抢卡策略</button>`, "非池主管理员在共享池应保留只读「抢卡策略」");
    has(peerAdmActs, 'data-popmenu="colab-pool-more"', "非池主管理员在共享池应保留「更多 ▾」");
    run(C, 'ME = {name: "solo", account: "solo", admin: false, write: true};');

    // 5. #1426 独立「成员与邀请」抽屉（#/colab/edit/<pid>/members）与池主「设置」抽屉（#/colab/edit/<pid>）彻底分离
    const parsed = run(C, 'parseDrw("#/colab/edit/colab%3Asolo/members")');
    ok(parsed?.drw?.k === "colabedit" && parsed?.drw?.id === "colab:solo" && parsed?.drw?.section === "members",
      "parseDrw 应解析 #/colab/edit/<pid>/members 的 section=members");
    ok(run(C, 'dBackLabel("#/colab/edit/colab%3Asolo/members")') === "成员与邀请",
      "带 /members 段的抽屉返回标签应为「成员与邀请」");
    ok(run(C, 'dBackLabel("#/colab/edit/colab%3Asolo")') === "设置",
      "不带段的编辑抽屉返回标签应保持「设置」");
    ok(run(C, 'typeof colabEditSync === "undefined"'), "已废弃的 colabEditSync 滚动定位辅助函数应彻底删除");
    // 5a. 池主单人池打开 #/colab/edit/<pid>/members：纯粹只有成员与邀请相关内容，无基础配置/订阅/供给端/权重/保存按钮
    run(C, 'nav("#/colab/edit/colab%3Asolo/members")');
    ok(run(C, 'DKEY') === "colabedit:colab:solo:members", "成员抽屉 DKEY 应区分于设置抽屉");
    const soloMemHtml = el(C, "drwp").innerHTML;
    clean(soloMemHtml, "#1426 池主单人池成员与邀请抽屉");
    has(soloMemHtml, "成员与邀请 · ", "成员抽屉标题应为「成员与邀请 · <池名>」");
    has(soloMemHtml, 'data-colab-members-sec="1"', "应展示成员与邀请管理区");
    has(soloMemHtml, 'data-colab-invite-picker="1"', "单人池成员抽屉应展示邀请选择器");
    for (const forbidden of ["基础配置", "月度订阅与到期提醒", "本机供给端与 Drive 体检", 'data-colab-weights="1"', "保存设置", "保存成员权重"]) {
      ok(!soloMemHtml.includes(forbidden), `单人池成员抽屉不应包含 ${forbidden}`);
    }
    has(soloMemHtml, ">关闭<", "单人池成员抽屉底部应只有关闭按钮");

    // 5b. 池主多人池打开 #/colab/edit/<pid>/members：仅含成员与邀请 + 成员调度权重，底部为「保存成员权重」+「关闭」
    const reqs = [];
    C.LIVE = true;
    C.poll = () => {};
    C.fetch = async (u, o) => {
      reqs.push([o?.method || "GET", String(u), o?.body ? JSON.parse(o.body) : null]);
      if (String(u).endsWith("/members")) return {ok: true, status: 200, json: async () => ({active: [{user: "solo", role: "owner"}, {user: "bob", role: "member"}], pending: [], revocations: []})};
      if (String(u).endsWith("/host")) return {ok: true, status: 200, json: async () => ({provider: {online: true, configured: true}})};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    run(C, 'nav("#/colab/edit/colab%3Ateam/members")');
    await new Promise(r => setTimeout(r, 15));
    ok(run(C, 'DKEY') === "colabedit:colab:team:members" && run(C, 'CED.mode') === "members",
      "多人池成员抽屉 DKEY 与 CED.mode 应正确");
    ok(reqs.some(([m, u]) => m === "GET" && u.endsWith("/colab:team/members")), "成员抽屉应按需拉取 /members");
    ok(!reqs.some(([m, u]) => m === "GET" && u.endsWith("/colab:team/host")), "成员抽屉不应无谓拉取 /host");
    const teamMemHtml = el(C, "drwp").innerHTML;
    clean(teamMemHtml, "#1426 池主多人池成员与邀请抽屉");
    has(teamMemHtml, 'data-colab-members-sec="1"');
    has(teamMemHtml, 'data-colab-weights="1"', "多人池成员抽屉应包含成员调度权重");
    has(teamMemHtml, "保存成员权重", "多人池成员抽屉底部应显示保存成员权重按钮");
    for (const forbidden of ["基础配置", "月度订阅与到期提醒", "本机供给端与 Drive 体检", "保存设置"]) {
      ok(!teamMemHtml.includes(forbidden), `多人池成员抽屉不应包含 ${forbidden}`);
    }
    // 即使设置草稿被改，点「保存成员权重」也只提交 {member_weights}，严禁覆盖池设置或订阅
    reqs.length = 0;
    run(C, 'CED.form.label = "严禁误提交"; CED.form.require_drive_sync = false; CED.form.weights.bob = "2";');
    await run(C, 'colabEditAct("save")');
    const saveCalls = reqs.filter(([m]) => m === "POST");
    ok(saveCalls.length === 1 && saveCalls[0][1] === "api/colab/pools/colab:team/config" && JSON.stringify(saveCalls[0][2]) === JSON.stringify({member_weights: {bob: 2}}),
      `成员抽屉保存权重应仅发 /config {member_weights}：${JSON.stringify(saveCalls)}`);

    // 5c. 切换回池主「设置」抽屉（#/colab/edit/<pid>）：彻底不含成员邀请/待接受/撤权/权重，且不无谓拉取 /members，不串态
    reqs.length = 0;
    run(C, 'nav("#/colab/edit/colab%3Ateam")');
    await new Promise(r => setTimeout(r, 15));
    ok(run(C, 'DKEY') === "colabedit:colab:team" && run(C, 'CED.mode') === "settings",
      "切换到设置抽屉时 DKEY 变更且 CED.mode 重置为 settings");
    ok(run(C, 'CED.form.label') === "团队共享 Colab 池", "切抽屉后应重置表单状态，不得残留成员抽屉脏数据");
    ok(!reqs.some(([m, u]) => m === "GET" && u.endsWith("/colab:team/members")), "池主纯设置抽屉不应无谓请求 /members");
    const teamSetHtml = el(C, "drwp").innerHTML;
    clean(teamSetHtml, "#1426 池主纯设置抽屉");
    has(teamSetHtml, "基础配置");
    has(teamSetHtml, "月度订阅与到期提醒");
    has(teamSetHtml, "本机供给端与 Drive 体检");
    has(teamSetHtml, "保存设置");
    for (const forbidden of ['data-colab-members-sec="1"', 'data-colab-invite-picker="1"', 'data-colab-weights="1"', "成员与邀请管理", "待接受邀请", "离池撤权进度"]) {
      ok(!teamSetHtml.includes(forbidden), `池主设置抽屉严禁包含 ${forbidden}`);
    }

    // 5d. 非池主成员直接访问 #/colab/edit/<pid>/members 兜底不报错，且不含基础设置
    C.LIVE = false;
    run(C, 'nav("#/colab/edit/colab%3Apeer/members")');
    const peerMemHtml = el(C, "drwp").innerHTML;
    clean(peerMemHtml, "#1426 非池主直达成员抽屉兜底");
    has(peerMemHtml, "成员与邀请 · ");
    has(peerMemHtml, 'data-colab-members-ro="1"', "非池主直达成员抽屉应展示只读成员区");
    ok(!peerMemHtml.includes("基础配置") && !peerMemHtml.includes("本机供给端与 Drive 体检"),
      "非池主直达成员抽屉不应展示基础配置或供给端体检");

    // 6. 保留 core.js:scrollDrawerTo 几何定位与回退能力（help.js / project.js 共用）
    const syncRes = run(C, `(() => {
      let sivCalls = 0;
      const rBody = {scrollTop: 40, getBoundingClientRect: () => ({top: 60, bottom: 460, height: 400, width: 580, left: 900})};
      const rSec = {scrollIntoView: () => { sivCalls++; }, getBoundingClientRect: () => ({top: 300, bottom: 420, height: 120, width: 540, left: 916})};
      const rPane = {querySelector: sel => sel === ".db" ? rBody : null};
      scrollDrawerTo(rPane, rSec, 8);
      const rectStartTop = rBody.scrollTop;
      rBody.scrollTop = 100;
      const rVis = {getBoundingClientRect: () => ({top: 120, bottom: 200, height: 80, width: 540, left: 916})};
      scrollDrawerTo(rPane, rVis, 8, {block: "nearest"});
      const rectNearestStay = rBody.scrollTop;
      rBody.scrollTop = 100;
      const rBelow = {getBoundingClientRect: () => ({top: 440, bottom: 520, height: 80, width: 540, left: 916})};
      scrollDrawerTo(rPane, rBelow, 8, {block: "nearest"});
      const rectNearestDown = rBody.scrollTop;
      const cBody = {scrollTop: 0, getBoundingClientRect: () => ({top: 0, bottom: 0, height: 0, width: 0})};
      const cCard = {offsetTop: 200, offsetParent: cBody};
      const cInner = {offsetTop: 48, offsetParent: cCard, getBoundingClientRect: () => ({top: 0, bottom: 0, height: 0, width: 0})};
      scrollDrawerTo({querySelector: sel => sel === ".db" ? cBody : null}, cInner, 8);
      return {sivCalls, rectStartTop, rectNearestStay, rectNearestDown, chainTop: cBody.scrollTop};
    })()`);
    ok(syncRes.sivCalls === 0 && syncRes.rectStartTop === 272 && syncRes.rectNearestStay === 100 && syncRes.rectNearestDown === 168 && syncRes.chainTop === 240,
      `scrollDrawerTo 几何定位与回退应准确：${JSON.stringify(syncRes)}`);
  });
  t("overview", "#1605 在线 60s 内例行自动对账渲染温和蓝态且不标红（中英双语）", () => {
    const now = 1770000000;
    const basePool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice 池", members: ["alice"], shared: false, is_owner: true,
      max_concurrent: 2, effective_cap: 2, gpu_order: ["A100"], high_mem: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5},
      warm_cards: [], manual_online: [], adoptable_sessions: [], waiting: [], waiting_total: 0,
      grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
      grab_attention: null,
      grab_progress: {
        active: true, lease_frozen: false, has_reconcile_block: true, has_reconcile_attention: false,
        targets: [{accel: "A100", high_mem: false}], next_check_at: now + 30, rate_limit_until: null, tier_cool: {}, ineligible_tiers: {},
        tasks: [{
          id: "cg-q1", status: "needs_reconcile", job_name: "j_run", project: "proj-a",
          targets: [{accel: "A100", high_mem: false}], try_count: 1, err_count: 0,
          reconciling_quiet: true, last_note: "分配回执异常（网络瞬态抖动 · 503），正在核对会话",
        }],
      },
    };
    const me = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const snap = {generated: now, hosts: [], projects: [], colab_pools: [basePool], colab_invitation_count: 0};
    const C = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", me});
    const next = run(C, `colabGrabNextInfo(colabGrabProgressOf(D.colab_pools[0]), ${now}, D.colab_pools[0])`);
    ok(next?.kind === "reconciling" && next?.targetAt === null, "静默核对中应返回 reconciling 且无倒计时：" + JSON.stringify(next));
    const sec = run(C, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    clean(sec, "#1605 例行确认进度卡");
    has(sec, "正在确认运行状态");
    has(sec, "确认中");
    has(sec, "b-mute");
    has(sec, "Colab 暂不可用 (503)，正在确认是否已开卡");
    ok(!sec.includes("分配回执异常") && !sec.includes("网络瞬态抖动") && !sec.includes("正在核对会话"), "主卡不应再透出旧内部术语：" + sec);
    ok(!sec.includes("is-warn") && !sec.includes("is-bad") && !sec.includes("b-bad") && !sec.includes("需恢复"), "60s 内例行确认不得标红或显需恢复：" + sec);
    ok(!sec.includes("grab-reconcile") && !sec.includes("发起只读核对"), "主卡例行确认不应展示发起只读核对按钮：" + sec);
    ok(run(C, "colabNavAlerts()") === 0, "60s 内例行确认不得触发侧边栏红点");
    // 抽屉视图同样不给静默确认卡加 grab-att 红框，并验证旧摘要归一化
    run(C, 'CGRAB = {pid: "colab:alice", loading: false, busy: false, err: null, note: null, cfg: null, data: {pool_id: "colab:alice", is_owner: true, targets: [{accel: "A100", high_mem: false}], provider: {online: true, reconciled: true}, grab: {lease_frozen: false, tasks: [{id: "cg-q1", status: "needs_reconcile", job_name: "j_run", reconciling_quiet: true, try_count: 1, err_count: 0, last_note: "提交回执超时，正在核对会话"}]}}}');
    const drw = run(C, 'colabGrabDrawer("colab:alice")');
    has(drw, "确认中");
    has(drw, "b-mute");
    has(drw, "开卡响应超时，正在确认是否已开卡");
    ok(!drw.includes("grab-att"), "抽屉中 60s 内例行确认不应加 grab-att 红框：" + drw);
    // 历史文案归一化（中英双语）
    ok(run(C, 'colabFriendlyErr("分配回执异常（），正在核对会话")') === "未收到开卡结果，正在确认", "空原因旧文案应归一化");
    ok(run(C, 'colabFriendlyErr("网络瞬态抖动 · HTTPStatusError · 503 · 60s")') === "Colab 暂不可用 (503) · HTTPStatusError · 60s", "旧 503 带标记应归一化");
    ok(run(C, 'colabFriendlyErr("网络瞬态抖动 · 502")') === "Colab 服务异常 (502)", "旧 502 应归一化");
    ok(run(C, 'colabFriendlyErr("网络瞬态抖动 · SSLError")') === "连接抖动 · SSLError", "旧 SSLError 应归一化");
    ok(run(C, 'colabFriendlyErr("供给侧已确认停止实例")') === "已停止", "旧停卡原因应归一化");
    // 英文模式零裸中文
    const CE = mkCtx(ovSrc, snap, {hash: "#/colab", filename: "overview.js", me: {...me, lang: "en", resolved_lang: "en"}});
    const secEn = run(CE, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(secEn, "Checking");
    has(secEn, "Checking runtimes");
    has(secEn, "Colab unavailable (503), checking if started");
    ok(run(CE, 'colabFriendlyErr("网络瞬态抖动 · 502")') === "Colab service error (502)", "英文旧 502 应归一化");
    ok(run(CE, 'colabFriendlyErr("网络瞬态抖动 · SSLError")') === "Connection blip · SSLError", "英文旧 SSLError 应归一化");
    ok(run(CE, 'colabFriendlyErr("供给侧已确认停止实例")') === "Stopped", "英文旧停卡原因应归一化");
    // 超时（has_reconcile_attention=true）照常标红 warnings
    const overPool = structuredClone(basePool);
    overPool.grab_attention = {tripped: false, needs_reconcile: true, frozen: false, paused: false, paused_only: false, count: 1, title: "有 Colab 实例需确认", msg: "滞留待确认"};
    overPool.grab_progress.has_reconcile_attention = true;
    overPool.grab_progress.tasks[0].reconciling_quiet = false;
    const CO = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [overPool], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me});
    const secOver = run(CO, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(secOver, "is-warn");
    has(secOver, "b-bad");
    has(secOver, "需人工确认");
  });
  t("overview", "#1640 跨成员视角下 warm_cards/manual_online 脱敏水位回退与 0/null 区分", () => {
    const now = 1770000000;
    const pool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice 池", members: ["alice", "carol"], shared: true, is_owner: false,
      max_concurrent: 2, effective_cap: 2, gpu_order: ["T4"], high_mem: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      warm_cards: [{
        host_id: "colab-hot", instance_id: "i-hot", state: "busy", accel: "T4",
        metrics: {gpus: [{used: 2048, total: 16384, util: 0}], cpu_used: 0, cpu_total: 6, mem_used: 3.25, mem_total: 12},
      }],
      manual_online: [{
        host_id: "colab-man", instance_id: "i-man", label: "手工 T4", accel: "T4",
        metrics: {gpus: [{used: 0, total: 16384, util: 0}], cpu_used: 1.5, cpu_total: 4, mem_used: 0, mem_total: 8},
      }],
      adoptable_sessions: [], waiting: [], waiting_total: 0,
    };
    const me = {name: "carol", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const C = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [pool], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me});
    // 1. colabHostMetrics 优先级与 0 / null 严格区分
    const prio = run(C, `colabHostMetrics({status:{info:{gpus:[{used:4096,total:16384,util:0}],cpu_used:0,cpu_quota:2,mem:{used:0,limit:10}}}}, {metrics:{gpus:[{used:1024,total:16384,util:55}],cpu_used:3,cpu_total:6,mem_used:5,mem_total:12}})`);
    ok(prio.gpus[0].used === 4096 && prio.gpus[0].util === 0 && prio.cUsed === 0 && prio.cTot === 2 && prio.mUsed === 0 && prio.mTot === 10,
      "host.status.info 有效时应优先使用并保留真实 0：" + JSON.stringify(prio));
    const fb = run(C, `colabHostMetrics({status:{info:{}}}, {metrics:{gpus:[{used:2048,total:16384,util:0}],cpu_used:1.5,cpu_total:6,mem_used:3.25,mem_total:12}})`);
    ok(fb.gpus[0].used === 2048 && fb.gpus[0].util === 0 && fb.cUsed === 1.5 && fb.cTot === 6 && fb.mUsed === 3.25 && fb.mTot === 12,
      "host.status.info 为空时应平滑回退 fallback.metrics：" + JSON.stringify(fb));
    const empty = run(C, `colabHostMetrics(null, {metrics:null})`);
    ok(empty.gpus.length === 0 && empty.cUsed === null && empty.cTot === null && empty.mUsed === null && empty.mTot === null,
      "双空时不得把 null 伪造为 0：" + JSON.stringify(empty));
    // 2. 跨成员渲染：D.hosts 为空时仍准确渲染汇总条与两张实例卡
    const bars = run(C, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabCompactResBars(p, le, ${now}); })()`);
    clean(bars, "#1640 跨成员水位汇总条");
    has(bars, "2.0/32.0G");
    has(bars, "1.5/10.0核");
    has(bars, "3.3/20.0G");
    has(bars, ">0%</b>");
    ok(!bars.includes("等待实例上报"), "有 metrics 时汇总区不得卡在等待上报：" + bars);
    const racks = run(C, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabRacksSec(p, le, ${now}); })()`);
    clean(racks, "#1640 跨成员实例卡片");
    has(racks, "2/16G");
    has(racks, "0/16G");
    has(racks, "0.0/6.0核");
    has(racks, "1.5/4.0核");
    has(racks, "3.3/12.0 G");
    has(racks, "0.0/8.0 G");
    has(racks, ">0%</span>");
    // 3. metrics 为 null 时仍保持原等待提示，不伪造 0
    const nullPool = structuredClone(pool);
    nullPool.warm_cards[0].metrics = null;
    nullPool.manual_online[0].metrics = null;
    const CN = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [nullPool], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me});
    const waitBars = run(CN, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabCompactResBars(p, le, ${now}); })()`);
    has(waitBars, "等待实例上报显存");
    has(waitBars, "等待实例上报 CPU");
    has(waitBars, "等待实例上报内存");
    const waitRacks = run(CN, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabRacksSec(p, le, ${now}); })()`);
    ok(!waitRacks.includes("纯 CPU"), "manual_online GPU 实例尚无 metrics 时不应误标纯 CPU：" + waitRacks);
    // 4. 仅 total 存在而 used/util 为 null 时显示 — 而非伪造 0
    const partPool = structuredClone(pool);
    partPool.warm_cards[0].metrics = {gpus: [{used: null, total: 16384, util: null}], cpu_used: null, cpu_total: 6, mem_used: null, mem_total: 12};
    partPool.manual_online = [];
    const CP = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [partPool], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me});
    const partBars = run(CP, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabCompactResBars(p, le, ${now}); })()`);
    has(partBars, "—/16.0G");
    has(partBars, "共 6.0 核");
    has(partBars, "—/12.0G");
    ok(!partBars.includes("0.0/16.0G") && !partBars.includes("0.0/12.0G"), "used 为 null 时不得伪造 0：" + partBars);
    const partRacks = run(CP, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabRacksSec(p, le, ${now}); })()`);
    has(partRacks, "—/16G");
    has(partRacks, "—/6.0核");
    has(partRacks, "—/12.0 G");
    // 5. 英文模式零裸中文
    const CE = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [pool], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me: {...me, lang: "en", resolved_lang: "en"}});
    const barsEn = run(CE, `(() => { const p = D.colab_pools[0]; const le = colabPoolLiveEntries(p, new Map()); return colabCompactResBars(p, le, ${now}); })()`);
    has(barsEn, "2.0/32.0G");
    has(barsEn, "1.5/10.0 cores");
    ok(!/[\u4e00-\u9fff]/.test(barsEn), "英文模式水位条不应含裸中文：" + barsEn);
  });

  ta("overview", "#1646 Colab 池对齐常规算力池可观测性与排障能力（colab_invite 活跃共享拼卡场景）", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    if (snap._colab_host) delete snap._colab_host["colab:boss"];
    const calls = [];
    let ledgerCalls = 0;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const fakeFetch = async (u, o) => {
      calls.push(u);
      if (u.startsWith("api/colab/pools/colab:boss/series")) {
        return {ok: true, status: 304, headers: {get: () => '"etag-1"'}, json: async () => ({})};
      }
      if (u.startsWith("api/colab/pools/colab:boss/ledger")) {
        ledgerCalls += 1;
        const rows = Array.from({length: 50}, (_, i) => ({
          id: 100 + i + (ledgerCalls > 1 ? 1000 : 0), t0: snap.generated - 3600 * (i + 2), t1: snap.generated - 3600 * (i + 1),
          kind: i === 0 ? "pool_idle" : "pool_job", user: i % 2 ? "amy" : "boss",
          project: i === 0 ? null : "proj-a", job_name: i === 0 ? null : `job_${i}`,
          cu: ledgerCalls > 1 ? 2.0 : 1.25, rate_est: 2.5, estimated: i === 0,
        }));
        return {ok: true, status: 200, json: async () => ({
          pool_id: "colab:boss", total_cu: ledgerCalls > 1 ? 100.0 : 62.5,
          by_kind: {pool_job: ledgerCalls > 1 ? 98.0 : 61.25, pool_idle: ledgerCalls > 1 ? 2.0 : 1.25, personal: 0, external: 0}, rows,
        })};
      }
      if (u.startsWith("api/colab/pools/colab:boss/queue")) {
        const m = u.match(/offset=(\d+)&limit=(\d+)/);
        const off = Number(m?.[1] || 0);
        return {ok: true, status: 200, json: async () => ({
          items: [{job_id: 900 + off, pool_rank: off + 1, name: `paged_job_${off + 1}`, project: "proj-a", queue: "colab.txt", user: "boss", status: "queued", eta_state: "waiting_grab", wait_s: 120}],
          total: 55, offset: off, limit: 50, has_more: off + 1 < 55,
        })};
      }
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => ({
          ok: true, pool_id: "colab:boss", is_owner: true,
          provider: {online: true, reconciled: true, configured: true, host_label: "mac-studio", os: "macOS", version: "1.2.3", age_s: 12, last_reconciled_at: snap.generated - 30},
          targets: [{accel: "A100", high_mem: true}],
          grab: {settings: {interval_s: 30, default_wait_h: null}, error_streak: 2, rate_limit_streak: 1, last_check: {t: snap.generated - 10, accel: "A100", tier: 1}, tasks: [], history: []},
        })};
      }
      if (u === "api/colab/pools/colab:boss/members") {
        const md = structuredClone(snap._colab_members["colab:boss"]);
        md.active[1].public_share = {state: "shared", error_code: null, can_retry: false};
        return {ok: true, status: 200, json: async () => md};
      }
      if (u.startsWith("records.json")) {
        return {ok: true, status: 200, json: async () => ({rows: [{t: snap.generated - 60, kind: "colab_grab", host: "colab:boss", msg: "已分配 A100 实例"}], more: false})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(snap)};
    };

    const C = mkCtx(ovSrc, snap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    // 1. 顶部 4 段并发条图例、共用 .pm-row 成员排行（近 7 天同口径 / 仅超用标克制「超用」/ 无「待补」「正常」「is-self」紫框 / 7天限额 / 空闲成员折叠）与单人池不虚构超用
    const h = page(C, "#/colab/mine/colab%3Aboss");
    clean(h, "#1646 colab_invite 共享拼卡池主视图");
    has(h, 'class="pbar-leg colab-slim-leg');
    has(h, "运行 ");
    has(h, "待命 ");
    has(h, "申请 ");
    has(h, "手工 ");
    has(h, "近 7 天 CU · 实色为保底内 · 斜纹为超保底 · 竖线为保底参考");
    has(h, "近 7 天合计 ");
    has(h, 'class="due pm-due"');
    has(h, "pm-over");
    has(h, ">超用</span>");
    ok(!h.includes(">待补</span>") && !h.includes(">超额</span>"), "Colab 共享池应去掉噪眼的「待补」绿标，统一仅标克制的「超用」");
    has(h, 'class="pm-row"');
    has(h, 'class="pm-stat-main"');
    has(h, 'class="pm-stat-sub"');
    ok(!/<span class="pm-stat-sub">[^<]*·/.test(h), "成员统计次行不应出现折行前导 ·");
    ok(!h.includes("colab-pm-row") && !h.includes("pm-row is-self"), "Colab 共享池复用共用 .pm-row，不再使用 colab-pm-row 或本人整行高亮框");
    has(h, 'class="badge b-ok pm-me">你</span>');
    has(h, "7天 12.4/50.0 CU");
    has(h, 'class="dfold pool-idle-mems" data-pfold="colab-idle:colab:boss"');
    has(h, "claire");
    has(h, "#1");
    has(h, 'data-colab-timeline="colab:boss"', "#1647 应渲染 Colab 池内轻量时间线");
    // 历史趋势面板 ? 移至右下角 CU | 占卡时长 切换器旁，不再挂在右上角
    const chHd = (h.match(/<div class="pool-hist-panel colab-hist-panel"[\s\S]*?<div class="ph-hd">([\s\S]*?)<\/div>\s*(?:<div class="ph-err|<div class="ph-svg-wrap)/) || [])[1] || "";
    const chCtrl = (h.match(/<div class="ph-u-ctrl">([\s\S]*?)<\/div>\s*<\/div>/) || [])[1] || "";
    ok(chHd && !chHd.includes('data-help="colab_usage"'), "Colab 历史趋势右上角不再挂载 colab_usage 问号");
    has(chCtrl, 'data-help="colab_usage"', "Colab 历史趋势问号应移至右下角 CU | 占卡时长 切换器旁");

    // 极小用量门槛（< 1.0 CU）与全历史 CU 口径错位回归：555.1 全历史 + 0 近 7 天 vs 10.0 全历史 + 0.0051 近 7 天
    const tinySnap = structuredClone(snap);
    tinySnap.colab_pools[0].member_stats = [
      {user: "boss", role: "owner", cu_total: 555.1, cu_7d: 0, weight: 1, due_share: 0.5, actual_share: 0, fair_rank: 1, fair_state: "ok", running: 0, queued: 0},
      {user: "amy", role: "member", cu_total: 10.0, cu_7d: 0.0051, weight: 1, due_share: 0.5, actual_share: 1.0, fair_rank: 2, fair_state: "ok", running: 1, queued: 0},
    ];
    const CTiny = mkCtx(ovSrc, tinySnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hTiny = page(CTiny, "#/colab/mine/colab%3Aboss");
    const tinyPm = (hTiny.match(/<div class="pm-sec">[\s\S]*?<div class="pool-res-box">/) || [""])[0];
    has(tinyPm, "0.0 CU</b><span class=\"mut num\"> (0%)</span>", "boss 行应按近 7 天 0 CU (0%) 展示，严禁混用 555.1 累计 CU");
    has(tinyPm, "0.0051 CU</b><span class=\"mut num\"> (100%)</span>", "amy 行应按近 7 天 0.0051 CU (100%) 展示");
    ok(!tinyPm.includes(">555.1 CU<"), "555.1 全历史 CU 不应直接出现在行尾数值中");
    has(tips(tinyPm), "555.1", "全历史累计 CU 应保留在悬停 tooltip 中");
    ok(!tinyPm.includes("pm-over") && !tinyPm.includes(">超用</span>"), "近 7 天全池 < 1.0 CU（fair_state=ok）时绝不可画超用斜纹或标「超用」");

    // 达到 >= 1.0 CU 且后端返回 over / under 时：仅 over 画斜纹并标「超用」，under 不标「待补」
    const overSnap = structuredClone(tinySnap);
    overSnap.colab_pools[0].member_stats[0] = {...overSnap.colab_pools[0].member_stats[0], cu_7d: 2.0, actual_share: 2 / 14, fair_rank: 1, fair_state: "under"};
    overSnap.colab_pools[0].member_stats[1] = {...overSnap.colab_pools[0].member_stats[1], cu_7d: 12.0, actual_share: 12 / 14, fair_rank: 2, fair_state: "over"};
    const hOver = page(mkCtx(ovSrc, overSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe}), "#/colab/mine/colab%3Aboss");
    const overPm = (hOver.match(/<div class="pm-sec">[\s\S]*?<div class="pool-res-box">/) || [""])[0];
    has(overPm, "pm-over", "fair_state=over 时应渲染超保底斜纹");
    has(overPm, ">超用</span>", "fair_state=over 时应标克制的「超用」");
    ok(!overPm.includes(">待补</span>") && !overPm.includes(">正常</span>"), "under/ok 态不渲染噪眼的「待补」或「正常」徽标");

    const soloSnap = structuredClone(snap);
    soloSnap.colab_pools[0].members = ["boss"];
    soloSnap.colab_pools[0].shared = false;
    soloSnap.colab_pools[0].member_stats = [{user: "boss", role: "owner", cu_total: 10, cu_7d: 5, weight: 1, due_share: 1, actual_share: 1, fair_rank: null, fair_state: "ok", running: 1, queued: 0}];
    const CSolo = mkCtx(ovSrc, soloSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hSolo = page(CSolo, "#/colab/mine/colab%3Aboss");
    ok(!hSolo.includes(">超用<") && !hSolo.includes("fair-rk"), "单人池不得虚构超用态或公平顺位");

    // 2. 历史趋势图：新 Tab（CPU/内存）、CU/占卡时长切换、peak_ts / cu.avg 与 CPU 缺上限退化无 NaN/null%
    has(h, 'data-ch-tab="cpu"');
    has(h, 'data-ch-tab="mem"');
    has(h, 'data-ch-metric="cu"');
    has(h, 'data-ch-metric="gpu_h"');
    run(C, 'colabHistAct("metric", "colab:boss", "gpu_h")');
    const hGh = el(C, "view").innerHTML;
    clean(hGh, "#1646 成员占卡时长");
    has(hGh, "卡时");
    run(C, 'colabHistAct("tab", "colab:boss", "cu")');
    has(el(C, "view").innerHTML, "均值 ", "CU 趋势底栏应展示 cu.avg");
    run(C, 'colabHistAct("tab", "colab:boss", "cpu")');
    const hCpu = el(C, "view").innerHTML;
    clean(hCpu, "#1646 CPU 历史曲线");
    has(hCpu, "核");
    run(C, 'colabHistAct("tab", "colab:boss", "mem")');
    const hMem = el(C, "view").innerHTML;
    clean(hMem, "#1646 内存历史曲线");
    has(hMem, "G");
    // CPU 缺上限 cpu_pct 为 null 时退化显示核数，严禁出现 NaN/null%
    const nullCpuSnap = structuredClone(snap);
    const ser24 = nullCpuSnap._colab_series["colab:boss"]["24h"];
    ser24.metrics.cpu_pct = ser24.metrics.cpu_pct.map(() => null);
    ser24.summary.cpu.avg_pct = null;
    ser24.summary.cpu.peak_pct = null;
    const CCpuNull = mkCtx(ovSrc, nullCpuSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    page(CCpuNull, "#/colab/mine/colab%3Aboss");
    run(CCpuNull, 'colabHistAct("tab", "colab:boss", "cpu")');
    const hCpuNull = el(CCpuNull, "view").innerHTML;
    clean(hCpuNull, "#1646 CPU null 退化");
    ok(!hCpuNull.includes("null%") && !hCpuNull.includes("NaN"), "CPU 缺上限时严禁出现 null% 或 NaN");
    has(hCpuNull, "均值 ");
    has(hCpuNull, "核");

    // 3. 在线卡 hostDrawer 下钻（仅 D.hosts 有权项）、拼卡槽 owner/cpus/ram_gb/运行时长、.pslot 悬停与整卡底栏保留
    has(h, 'data-drw="#/host-drw/colab-a100-hot"', "在 D.hosts 中的在线热卡应支持下钻");
    has(h, 'data-drw="#/host-drw/colab-demo-pack"', "拼卡主机应支持下钻");
    ok(!h.includes('data-drw="#/host-drw/colab-l4-idle"'), "不在 D.hosts 中的热卡不得提供死链下钻");
    has(h, "提交：amy");
    has(h, "提交：boss");
    has(h, "3.0 核");
    has(h, "8.0 G 内存");
    has(h, "已跑 ");
    has(h, "同卡拼跑 2 项");
    has(h, "已约 24.0 GiB 显存 · 16.0 G 内存 · 6.0 核");
    ok(!h.includes("已约 预留"), "拼卡底栏不得出现「已约 预留」重复文案");

    // 4. 主卡底部不再有折叠条，顶栏「更多 ▾」提供 CU 抽屉与池事件抽屉入口
    ok(!h.includes('data-cfold="colab-events:colab:boss"') && !h.includes('data-cfold="colab-cu:colab:boss"'), "主卡底部不应再渲染池事件或 CU 折叠区");
    ok(!h.includes('data-colab-drive-strip='), "主卡底部不应再渲染独立 Drive 横条");
    run(C, 'popToggle("menu:colab-pool-more", "colab:boss"); render(false);');
    const hMore = el(C, "view").innerHTML;
    has(hMore, 'data-drw="#/colab/cu/colab%3Aboss"', "池顶栏更多菜单应含 CU 额度与扣费明细");
    has(hMore, 'data-drw="#/colab/events/colab%3Aboss"', "池顶栏更多菜单应含池事件");
    run(C, "popClose()");
    run(C, 'nav("#/colab/events/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 25));
    const hEvDrw = el(C, "drwp").innerHTML;
    clean(hEvDrw, "#1717 池事件抽屉");
    has(hEvDrw, "池事件");
    has(hEvDrw, 'href="#/log?host=colab%3Aboss"');
    ok((hEvDrw.match(/全部记录 →/g) || []).length === 1, "池事件抽屉顶部仅保留 1 处「全部记录 →」");

    // 5. CU 独立抽屉自动加载、分类空烧汇总、时长/估算单价列、时间窗切换与加载更多解除 30 条硬截断
    run(C, 'nav("#/colab/cu/colab%3Aboss")');
    const hCuSnap = el(C, "drwp").innerHTML;
    clean(hCuSnap, "#1717 CU 独立抽屉首帧快照");
    has(hCuSnap, 'data-colab-cu-kinds="colab:boss"');
    has(hCuSnap, "空烧 5.0 CU");
    has(hCuSnap, "时长");
    has(hCuSnap, "估算单价");
    has(hCuSnap, 'data-cp-act="cu-win"');
    await new Promise(r => setTimeout(r, 25));
    ok(ledgerCalls >= 1, "打开 CU 抽屉应自动加载最新账本");
    const hCuLoaded = el(C, "drwp").innerHTML;
    clean(hCuLoaded, "#1646 CU 账本打开后自动加载");
    ok((hCuLoaded.match(/data-label="估算单价"/g) || []).length === 50, "应解除前 30 条硬截断，渲染全部 50 条");
    has(hCuLoaded, 'data-cp-act="cu-more"');
    has(hCuLoaded, "2.5/h");
    has(hCuLoaded, "估");
    await run(C, 'loadColabLedger("colab:boss", {win: "7d", limit: 50})');
    const hLed = el(C, "drwp").innerHTML;
    has(hLed, "100.0 CU", "切换时间窗重拉后应更新账本总额");
    const prevLedgerCalls = ledgerCalls;
    // 快照更新时若 CU 抽屉打开着，应按当前时间窗与已选 limit 静默重拉刷新，不卡旧值
    run(C, 'D.generated += 60; render(false);');
    await new Promise(r => setTimeout(r, 25));
    ok(ledgerCalls > prevLedgerCalls, "快照更新后应自动静默重拉已打开的 CU 抽屉");
    const hLedRef = el(C, "drwp").innerHTML;
    has(hLedRef, "100.0 CU", "静默重拉后应更新账本总额，不卡在旧值 62.5");
    ok(run(C, 'COLAB_LEDGER["colab:boss"].win === "7d" && COLAB_LEDGER["colab:boss"].limit === 50'), "静默刷新应保留当前时间窗与已加载条数");

    // 6. 排队分页加载更多
    const qSnap = structuredClone(snap);
    qSnap.colab_pools[0].waiting_total = 55;
    const CQ = mkCtx(ovSrc, qSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", fetch: fakeFetch, me: bossMe});
    const hQ = page(CQ, "#/colab/mine/colab%3Aboss");
    has(hQ, 'data-pqmore="colab:boss"', "排队超过当前展示条数时应显示加载更多按钮");
    await run(CQ, 'loadColabQueueMore("colab:boss", {foldKey: "cpq:colab:boss"})');
    ok(calls.some(u => u.startsWith("api/colab/pools/colab:boss/queue?offset=")), "应请求 Colab 池排队分页接口");

    // 7. 成员管理 public_share 胶囊 & 供给端诊断（有报错突出显示，无报错保持克制）
    run(C, 'nav("#/colab/edit/colab%3Aboss/members")');
    await new Promise(r => setTimeout(r, 25));
    const hMemDrw = el(C, "drwp").innerHTML;
    clean(hMemDrw, "#1646 成员管理 public_share");
    has(hMemDrw, 'data-colab-pub-share="amy"');
    has(hMemDrw, "公共：已共享");
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 25));
    const hGrabDrw = el(C, "drwp").innerHTML;
    clean(hGrabDrw, "#1646 抢卡抽屉供给端诊断");
    has(hGrabDrw, "mac-studio");
    has(hGrabDrw, "macOS");
    has(hGrabDrw, "版本 1.2.3");
    has(hGrabDrw, "上次对账 ");
    has(hGrabDrw, "连续报错 2 次");
    has(hGrabDrw, "连续限流 1 次");
    has(hGrabDrw, "最近巡检 ", "应按后端真实 last_check.t 结构渲染最近巡检时间");
    const calmDiag = run(C, 'colabProviderDiagHtml({host_label: "mini", version: "1.2.3", age_s: 5}, {error_streak: 0, rate_limit_streak: 0, last_check: {t: D.generated - 30, accel: "L4", tier: 1}}, D.generated, true)');
    ok(!calmDiag.includes("连续报错") && !calmDiag.includes("连续限流"), "无报错时不渲染告警角标");
    has(calmDiag, "最近巡检 ");

    // 8. 非池主共享池撤掉重复 3+1 个人态势卡，左栏直接以成员用量开篇，最快开跑收进排队区标题右侧
    const amySnap = structuredClone(snap);
    amySnap.colab_pools[0].is_owner = false;
    const CAmy = mkCtx(ovSrc, amySnap, {hash: "#/colab/shared/colab%3Aboss", filename: "overview.js", me: {name: "amy", role: "user", account: true, admin: false, write: true, own: ["proj-a"], hosts: [], pools: ["colab:boss"], scopes: ["read", "project"]}});
    const hAmy = page(CAmy, "#/colab/shared/colab%3Aboss");
    clean(hAmy, "#1646 非池主共享池无 3+1 态势卡");
    ok(!hAmy.includes("colab-me-strip") && !hAmy.includes("data-colab-me-strip"), "共享池应撤掉重复的 3+1 个人态势卡");
    has(hAmy, '<div class="pool-ws-left"><div class="pm-sec">', "共享池左栏应直接从成员用量开始与右栏趋势顶部平齐");
    has(hAmy, 'class="colab-q-myeta', "最快开跑提示应收进排队区");
    has(hAmy, "最快开跑");

    // 9. 英文模式零裸中文
    const CEn = mkCtx(ovSrc, snap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
    const hEn = page(CEn, "#/colab/mine/colab%3Aboss");
    const enStrip = hEn.replace(/Boss 共享池|Boss 精简授权池|Boss 旧版供给端池|Carol 协作共享池|Frank 缺邮箱池|Grace 共享异常池|拼卡示例|研究项目 [AB]|实验 [AB]|主项目|训练示例/g, "");
    ok(!enStrip.includes("运行 ") && !enStrip.includes("超用") && !enStrip.includes("待补") && !enStrip.includes("超额") && !enStrip.includes("近 7 天合计") && !enStrip.includes("池事件") && !enStrip.includes("估算单价") && !enStrip.includes("提交："), "英文模式不应残留 #1646/#1652 新增裸中文");
    has(hEn, "7d total ");
    has(hEn, "GPU-hours");
    has(hEn, "Memory");
    has(hEn, "Details →");
    run(CEn, 'popToggle("menu:colab-pool-more", "colab:boss"); render(false);');
    has(el(CEn, "view").innerHTML, "Pool events");
    has(el(CEn, "view").innerHTML, "CU lots &amp; charge ledger");
    run(CEn, "popClose()");
    run(CEn, 'nav("#/colab/events/colab%3Aboss")');
    has(el(CEn, "drwp").innerHTML, "Pool events");
    has(el(CEn, "drwp").innerHTML, "All logs →");
    run(CEn, 'nav("#/colab/cu/colab%3Aboss")');
    has(el(CEn, "drwp").innerHTML, "Idle burn");
    const enDrwStrip = el(CEn, "drwp").innerHTML.replaceAll(snap.colab_pools[0].label, "").replace(/Boss 共享池|拼卡示例|研究项目 [AB]|实验 [AB]|主项目|训练示例/g, "");
    ok(!/[\u4e00-\u9fff]/.test(enDrwStrip.replace(/<[^>]+>/g, "")), "英文模式 CU 抽屉不应残留裸中文");
  });

  ta("overview", "#1647/#1651/#1682 Colab 池内可拖动时间线（默认近景、四档分段切换、常驻空态、拖拽缩放、按需历史拉取、截断/403/切池复位与双语）与 R2 预览外排队 ETA 回归", async () => {
    const snap = JSON.parse(JSON.stringify(J("overview_colab_invite.json")));
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"]};
    const amyMe = {name: "amy", role: "user", account: true, admin: false, write: true, own: ["proj-a"], hosts: [], pools: ["colab:boss"], scopes: ["read", "project"]};

    // 1. colab_invite 真实 _timeline_view 输出：3 轨道、拼卡同轨分轨零重叠、收尾红线、权限下钻、图例与交互提示
    const C = mkCtx(ovSrc, snap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const h = page(C, "#/colab/mine/colab%3Aboss");
    clean(h, "#1647 colab_invite 时间线");
    has(h, 'data-colab-timeline="colab:boss"');
    has(h, "池内时间线");
    has(h, 'data-help="colab_timeline"');
    has(h, 'data-deadline-lane="colab-a100-hot"');
    has(h, 'data-deadline-lane="colab-l4-idle"');
    has(h, 'data-deadline-lane="colab-demo-pack"');
    has(h, 'class="colab-tl-lane-link" href="#/host-drw/colab-a100-hot" data-drw="#/host-drw/colab-a100-hot"');
    has(h, 'class="colab-tl-lane-link" href="#/host-drw/colab-demo-pack" data-drw="#/host-drw/colab-demo-pack"');
    ok(!h.includes('class="colab-tl-lane-link" href="#/host-drw/colab-l4-idle"'), "不在 D.hosts 的热卡轨不得提供死链下钻");
    const mRun2 = h.match(/<rect[^>]*y="([^"]+)"[^>]*data-tl-item="running-2"/);
    const mRun3 = h.match(/<rect[^>]*y="([^"]+)"[^>]*data-tl-item="running-3"/);
    ok(mRun2 && mRun3, "应渲染拼卡轨道的两个在跑块 running-2 和 running-3");
    ok(Number(mRun2[1]) !== Number(mRun3[1]), `拼卡并发任务应自动分轨不重叠（y=${mRun2[1]} vs ${mRun3[1]}）`);
    for (const lbl of ["在跑", "排队推演", "已完成", "失败", "收尾红线", "现在", "拖动平移"]) has(h, lbl);
    has(h, "本人");
    // 默认选「近景」且视口总宽小于 24 小时，渲染四档 .seg 分段开关且无原生 <select>
    has(h, 'class="seg colab-tl-seg"', "时间线顶栏应渲染 .seg 分段开关");
    ok(!/<section class="colab-tl-sec"[\s\S]*?<select\b/.test(h), "时间线严禁使用原生 <select>");
    has(h, 'data-colab-tl-win="near" data-colab-tl-pid="colab:boss" class="on" aria-pressed="true"', "默认应选中「近景」档");
    for (const lbl of ["近景", "24 小时", "7 天", "全部"]) has(h, lbl);
    const defGeom = run(C, 'COLAB_TL_GEOM["colab:boss"]');
    ok(defGeom && (defGeom.t1 - defGeom.t0) < 24 * 3600 && Math.abs((defGeom.t1 - defGeom.t0) - 5 * 3600) < 1, `默认近景视口应紧凑小于 24h（预期 5h），实际=${defGeom && (defGeom.t1 - defGeom.t0)}`);
    ok(!h.includes('data-colab-tl-now="colab:boss"'), "未拖动/缩放时不显示「回到现在」按钮");
    // 切换「24 小时」档位恢复 24h 口径
    run(C, 'colabTimelineSetMode("colab:boss", "day")');
    const dayGeom = run(C, 'COLAB_TL_GEOM["colab:boss"]');
    ok(dayGeom && Math.abs((dayGeom.t1 - dayGeom.t0) - 24 * 3600) < 1, `24 小时档视口总宽应为 24h，实际=${dayGeom && (dayGeom.t1 - dayGeom.t0)}`);
    has(el(C, "view").innerHTML, 'data-colab-tl-win="day" data-colab-tl-pid="colab:boss" class="on" aria-pressed="true"');
    // 2. 空池与缺失 timeline 仍常驻展示紧凑近景画布、now 线与清爽空态提示
    const emptySnap = structuredClone(snap);
    emptySnap.colab_pools[0].timeline = {now: snap.generated, win_start: snap.generated - 86400, win_end: snap.generated, days: 1, truncated: false, lanes: [], items: []};
    const CEmpty = mkCtx(ovSrc, emptySnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hEmpty = page(CEmpty, "#/colab/mine/colab%3Aboss");
    clean(hEmpty, "#1651 空池时间线");
    has(hEmpty, 'data-colab-timeline="colab:boss"', "空池仍须常驻渲染池内时间线模块");
    has(hEmpty, 'data-colab-tl-empty="1"', "空池应展示清爽空态提示");
    has(hEmpty, "当前窗口内暂无运行或排队记录，可向左拖动查看更早历史");
    has(hEmpty, 'class="colab-tl-now"', "空池时间线应保留 now 红竖线");
    const emptyHm = hEmpty.match(/<svg class="colab-tl-svg"[^>]*height="([\d.]+)"/);
    ok(emptyHm && Number(emptyHm[1]) === 76, `Colab 空池时间线应与单行实例高度对齐（18+36+4+18=76）：height=${emptyHm && emptyHm[1]}`);
    const emptyGeom = run(CEmpty, 'COLAB_TL_GEOM["colab:boss"]');
    ok(emptyGeom && (emptyGeom.t1 - emptyGeom.t0) === 6 * 3600, `空池近景应落回 6h 紧凑窗，实际=${emptyGeom && (emptyGeom.t1 - emptyGeom.t0)}`);
    // 无在跑/排队但有 6h 内刚完成任务时，近景适度左扩包住（总宽仍 < 24h）；仅有更早完成任务时保持 6h
    const recentDoneSnap = structuredClone(snap);
    const rdNow = recentDoneSnap.generated;
    recentDoneSnap.colab_pools[0].timeline = {
      now: rdNow, win_start: rdNow - 86400, win_end: rdNow, days: 1, truncated: false,
      lanes: [{id: "colab-a100-hot", host_id: "colab-a100-hot", label: "colab-a100-hot", accel: "A100", state: "idle", card_deadline: null, is_virtual: false}],
      items: [{id: "rd-1", lane_id: "colab-a100-hot", kind: "done", start_ts: rdNow - 3.5 * 3600, end_ts: rdNow - 3 * 3600, owner: "boss", project: "proj-a", job: "recent_job", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false}],
    };
    const CRd = mkCtx(ovSrc, recentDoneSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hRd = page(CRd, "#/colab/mine/colab%3Aboss");
    const rdGeom = run(CRd, 'COLAB_TL_GEOM["colab:boss"]');
    ok(rdGeom && (rdGeom.t1 - rdGeom.t0) < 24 * 3600 && rdGeom.t0 <= rdNow - 3.5 * 3600, `仅有近期完成任务时近景应左扩包住且小于 24h：${JSON.stringify(rdGeom)}`);
    has(hRd, 'data-tl-item="rd-1"', "近期完成任务应在默认近景内可见");
    const noTlSnap = structuredClone(snap);
    delete noTlSnap.colab_pools[0].timeline;
    const CNoTl = mkCtx(ovSrc, noTlSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hNoTl = page(CNoTl, "#/colab/mine/colab%3Aboss");
    clean(hNoTl, "#1651 缺失 timeline 兜底");
    has(hNoTl, 'data-colab-timeline="colab:boss"', "缺失 timeline 时也应常驻展示空时间线画布");
    has(hNoTl, 'data-colab-tl-empty="1"');

    // 2b. 拖拽平移、点击左栏链接不误拖拽、轮询保持偏移与档位、点分段按钮/回到现在复位、切 7天/全部与左拖超 24h 按需拉取历史、截断/403/切池复位
    const panSnap = structuredClone(snap);
    const panNow = panSnap.generated;
    panSnap.colab_pools[0].timeline = {
      now: panNow, win_start: panNow - 86400, win_end: panNow + 3600, days: 1, truncated: false,
      lanes: [
        {id: "colab-a100-hot", host_id: "colab-a100-hot", label: "colab-a100-hot", accel: "A100", state: "running", card_deadline: panNow + 3600, is_virtual: false},
      ],
      items: [
        {id: "cur-1", lane_id: "colab-a100-hot", kind: "running", start_ts: panNow - 1800, end_ts: panNow + 1800, owner: "boss", project: "proj-a", job: "cur_job", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
      ],
    };
    const tlCalls = [];
    let tlMode = "ok";
    const panFetch = async u => {
      tlCalls.push(u);
      if (u.startsWith("api/colab/pools/colab:boss/timeline")) {
        if (tlMode === "403") return {ok: false, status: 403, headers: {get: () => null}, json: async () => ({error: "forbidden"})};
        const reqDays = u.includes("days=60") ? 60 : 7;
        if (tlMode === "empty") {
          return {
            ok: true, status: 200, headers: {get: () => '"tl-empty"'},
            json: async () => ({now: panNow, win_start: panNow - reqDays * 86400, win_end: panNow, days: reqDays, truncated: false, lanes: [], items: []}),
          };
        }
        return {
          ok: true, status: 200, headers: {get: () => `"tl-v-${reqDays}"`},
          json: async () => ({
            now: panNow, win_start: panNow - reqDays * 86400, win_end: panNow + 3600, days: reqDays, truncated: true,
            lanes: [
              {id: "colab-a100-hot", host_id: "colab-a100-hot", label: "colab-a100-hot", accel: "A100", state: "running", card_deadline: panNow + 3600, is_virtual: false},
            ],
            items: reqDays === 60
              ? [
                {id: "oldest-45d", lane_id: "colab-a100-hot", kind: "done", start_ts: panNow - 45 * 86400, end_ts: panNow - 45 * 86400 + 3600, owner: "boss", project: "proj-a", job: "oldest_job", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
                {id: "old-hist-1", lane_id: "colab-a100-hot", kind: "done", start_ts: panNow - 3 * 86400, end_ts: panNow - 3 * 86400 + 3600, owner: "boss", project: "proj-a", job: "old_hist_job", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
              ]
              : [
                {id: "old-hist-1", lane_id: "colab-a100-hot", kind: "done", start_ts: panNow - 3 * 86400, end_ts: panNow - 3 * 86400 + 3600, owner: "boss", project: "proj-a", job: "old_hist_job", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
              ],
          }),
        };
      }
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => structuredClone(panSnap)};
    };
    const CPan = mkCtx(ovSrc, panSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", fetch: panFetch, me: bossMe});
    page(CPan, "#/colab/mine/colab%3Aboss");
    const boxTarget = {
      closest(sel) {
        if (sel === "[data-colab-tl-scroll]") return {getAttribute: k => k === "data-colab-tl-scroll" ? "colab:boss" : null, setPointerCapture() {}, releasePointerCapture() {}, getBoundingClientRect: () => ({left: 0, width: 860})};
        return null;
      },
    };
    const linkTarget = {
      closest(sel) {
        if (sel === "[data-colab-tl-scroll]") return boxTarget.closest(sel);
        if (sel.includes(".colab-tl-lane-link")) return {};
        return null;
      },
    };
    const clickSeg = mode => {
      const target = {
        closest(sel) {
          if (sel === "[data-colab-tl-win]") return {
            getAttribute: k => k === "data-colab-tl-win" ? mode : k === "data-colab-tl-pid" ? "colab:boss" : null,
            dataset: {colabTlWin: mode, colabTlPid: "colab:boss"},
          };
          return null;
        },
      };
      ctx.fire(CPan, "click", target);
    };
    // 点击左栏链接不触发拖拽态
    ctx.fire(CPan, "pointerdown", linkTarget, {button: 0, pointerId: 1, pointerType: "mouse", clientX: 40, clientY: 20});
    ok(run(CPan, "COLAB_TL_DRAG === null"), "点击左栏 .colab-tl-lane-link 不得启动拖拽");
    // 默认近景为 1h（< 24h）
    const gNear0 = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(gNear0 && Math.abs((gNear0.t1 - gNear0.t0) - 3600) < 1, `panSnap 默认近景应为 1h，实际=${gNear0 && (gNear0.t1 - gNear0.t0)}`);
    // 鼠标向右拖动画布 40px（仍在 24h 内，不触发历史拉取）
    ctx.fire(CPan, "pointerdown", boxTarget, {button: 0, pointerId: 2, pointerType: "mouse", clientX: 300, clientY: 40});
    ctx.fire(CPan, "pointermove", boxTarget, {pointerId: 2, clientX: 340, clientY: 40});
    ctx.fire(CPan, "pointerup", boxTarget, {pointerId: 2, clientX: 340, clientY: 40});
    const g1 = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(g1.t0 < gNear0.t0 - 100 && g1.t1 < gNear0.t1 - 100, `向右拖动应向左平移视口（${gNear0.t0} -> ${g1.t0}）`);
    const hDragged = el(CPan, "view").innerHTML;
    clean(hDragged, "#1651 拖动后视图");
    has(hDragged, 'data-colab-tl-now="colab:boss"', "拖动后顶栏应显示「回到现在」按钮");
    has(hDragged, 'data-colab-tl-rng="colab:boss"', "拖动后顶栏应显示当前窗口范围");
    const tlSecDragged = (hDragged.match(/<section class="colab-tl-sec"[\s\S]*?<\/section>/) || [""])[0];
    ok(tlSecDragged && !tlSecDragged.includes('class="on" aria-pressed="true"'), "手动拖动脱离预设后不应有高亮分段按钮");
    ok(!tlCalls.some(u => u.includes("/timeline?")), "未超 24h 不应触发历史按需拉取：" + JSON.stringify(tlCalls));
    // 概览轮询推进 generated 后，相对 now 的偏移保留，不跳回默认窗
    const prevOffA = run(CPan, 'COLAB_TL_VIEW["colab:boss"].a');
    run(CPan, "D.generated += 60; D.colab_pools[0].timeline.now = D.generated; render(false);");
    ok(run(CPan, 'COLAB_TL_VIEW["colab:boss"] && COLAB_TL_VIEW["colab:boss"].a === ' + prevOffA), "轮询刷新不应重置拖动后的相对视口偏移");
    // 点击当前档「近景」按钮即可一键复位并清除「回到现在」
    clickSeg("near");
    ok(run(CPan, '!COLAB_TL_VIEW["colab:boss"] && COLAB_TL_MODE["colab:boss"] === "near"'), "点「近景」分段按钮应复位手拖视口");
    ok(!el(CPan, "view").innerHTML.includes('data-colab-tl-now="colab:boss"'), "复位后应隐藏「回到现在」按钮");
    // 切「24 小时」并验证轮询保留所选档位
    clickSeg("day");
    const gDay = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(gDay && Math.abs((gDay.t1 - gDay.t0) - 24 * 3600) < 1, "切「24 小时」应重置为 24h 窗口");
    run(CPan, "D.generated += 60; D.colab_pools[0].timeline.now = D.generated; render(false);");
    ok(run(CPan, 'COLAB_TL_MODE["colab:boss"] === "day"'), "轮询刷新不应重置用户选中的窗口档位");
    // 拖动后点击「回到现在」复位回「近景」
    ctx.fire(CPan, "pointerdown", boxTarget, {button: 0, pointerId: 21, pointerType: "mouse", clientX: 300, clientY: 40});
    ctx.fire(CPan, "pointermove", boxTarget, {pointerId: 21, clientX: 340, clientY: 40});
    ctx.fire(CPan, "pointerup", boxTarget, {pointerId: 21, clientX: 340, clientY: 40});
    const nowBtnTarget = {
      closest(sel) {
        if (sel === "[data-colab-tl-now]") return {getAttribute: k => k === "data-colab-tl-now" ? "colab:boss" : null, dataset: {colabTlNow: "colab:boss"}};
        return null;
      },
    };
    ctx.fire(CPan, "click", nowBtnTarget);
    ok(run(CPan, '!COLAB_TL_VIEW["colab:boss"] && COLAB_TL_MODE["colab:boss"] === "near"'), "点击「回到现在」应复位回近景");
    // 切「24 小时」后向右拖拽 120px（左边界超 24h），应自动触发 /timeline?days=7
    clickSeg("day");
    ctx.fire(CPan, "pointerdown", boxTarget, {button: 0, pointerId: 3, pointerType: "mouse", clientX: 300, clientY: 40});
    ctx.fire(CPan, "pointermove", boxTarget, {pointerId: 3, clientX: 420, clientY: 40});
    ctx.fire(CPan, "pointerup", boxTarget, {pointerId: 3, clientX: 420, clientY: 40});
    await new Promise(r => setTimeout(r, 0));
    await new Promise(r => setTimeout(r, 0));
    ok(tlCalls.filter(u => u === "api/colab/pools/colab:boss/timeline?days=7").length === 1, "拖拽超 24h 应触发 1 次 /timeline?days=7：" + JSON.stringify(tlCalls));
    // 切「7 天」复用已缓存的 days=7 历史（不重复请求），渲染 old-hist-1 与截断提示
    clickSeg("week");
    const gWeek = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(gWeek && Math.abs((gWeek.t1 - gWeek.t0) - 7 * 86400) < 1, "「7 天」档视口总宽应为 7 天");
    ok(tlCalls.filter(u => u === "api/colab/pools/colab:boss/timeline?days=7").length === 1, "命中 days=7 缓存后不应重复请求");
    const hHist = el(CPan, "view").innerHTML;
    clean(hHist, "#1651 按需历史渲染");
    has(hHist, 'data-tl-item="old-hist-1"', "历史返回后应渲染更早历史任务条");
    has(hHist, 'data-colab-tl-truncated="1"', "truncated=true 时应展示截断提示");
    has(hHist, "更早记录已截断");
    // 切「全部」触发 /timeline?days=60，加载后覆盖最早记录（45 天前）到当前/最晚预测
    clickSeg("all");
    await new Promise(r => setTimeout(r, 0));
    await new Promise(r => setTimeout(r, 0));
    ok(tlCalls.filter(u => u === "api/colab/pools/colab:boss/timeline?days=60").length === 1, "切「全部」应触发 /timeline?days=60：" + JSON.stringify(tlCalls));
    const gAll = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(gAll && gAll.t0 <= panNow - 45 * 86400 && gAll.t1 >= panNow + 3600, `「全部」档应覆盖最早记录到最晚预测：${JSON.stringify(gAll)}`);
    has(el(CPan, "view").innerHTML, 'data-tl-item="oldest-45d"', "「全部」档应渲染 45 天前的最早历史任务");
    // 「全部」档无历史记录时保持紧凑可视窗口与空态提示，不隐藏模块
    tlMode = "empty";
    run(CPan, 'ensureColabTimeline(D.colab_pools[0], 60, true);');
    await new Promise(r => setTimeout(r, 0));
    await new Promise(r => setTimeout(r, 0));
    const hAllEmpty = el(CPan, "view").innerHTML;
    has(hAllEmpty, 'data-colab-timeline="colab:boss"', "「全部」无记录时仍须常驻显示时间线模块");
    has(hAllEmpty, 'data-colab-tl-empty="1"', "「全部」无记录时应显示空态提示");
    const gAllEmpty = run(CPan, 'COLAB_TL_GEOM["colab:boss"]');
    ok(gAllEmpty && (gAllEmpty.t1 - gAllEmpty.t0) === 6 * 3600, `「全部」无记录时应落回紧凑 6h 窗口，实际=${gAllEmpty && (gAllEmpty.t1 - gAllEmpty.t0)}`);
    // 切池复位：离开 colab:boss 到其他池再切回时不得串态
    const otherPool = structuredClone(panSnap.colab_pools[0]);
    otherPool.pool_id = "colab:other";
    otherPool.label = "Other Pool";
    run(CPan, `D.colab_pools.push(${JSON.stringify(otherPool)});`);
    page(CPan, "#/colab/mine/colab%3Aother");
    ok(run(CPan, '!COLAB_TL_MODE["colab:boss"] && !COLAB_TL_VIEW["colab:boss"] && COLAB_TL_FIT_W["colab:boss"] == null'), "切池时应清理旧池的时间线档位与视口状态");
    page(CPan, "#/colab/mine/colab%3Aboss");
    ok(run(CPan, 'colabTimelineMode("colab:boss") === "near" && !COLAB_TL_VIEW["colab:boss"]'), "切回原池应默认为近景且无残留视口偏移");
    // 403 失权时清理缓存与档位状态
    tlMode = "403";
    run(CPan, 'ensureColabTimeline(D.colab_pools[0], 30, true);');
    await new Promise(r => setTimeout(r, 0));
    ok(run(CPan, '!COLAB_TL_HIST["colab:boss"] && !COLAB_TL_VIEW["colab:boss"] && !COLAB_TL_MODE["colab:boss"]'), "历史接口返回 403 时应清理缓存、档位与视口状态");
    // 窄屏 375px 无 620px 最小宽强制横滚
    ok(run(CPan, '(() => { const r = colabTimelineSvgHtml(D.colab_pools[0], D.colab_pools[0].timeline, new Map(), D.generated, 335); return r.width === 335 && !r.svg.includes("min-width:620"); })()'), "窄屏 335px 应 1:1 自适应宽度，不锁死 620px");

    // 3. 合成富场景：failed / est_switch_ts / over_budget / redacted / 匿名脱敏 / 虚拟槽位 + 英文零裸中文
    const richSnap = structuredClone(snap);
    const now = richSnap.generated;
    richSnap.colab_pools[0].timeline = {
      now, win_start: now - 24 * 3600, win_end: now + 6 * 3600, days: 1, truncated: false,
      lanes: [
        {id: "colab-a100-hot", host_id: "colab-a100-hot", label: "colab-a100-hot", accel: "A100", state: "running", card_deadline: now + 5 * 3600, is_virtual: false},
        {id: "colab-l4-warm", host_id: "colab-l4-warm", label: "colab-l4-warm", accel: "L4", state: "idle", card_deadline: now + 4 * 3600, is_virtual: false},
        {id: "colab-t4-old", host_id: "colab-t4-old", label: "colab-t4-old", accel: "T4", state: "ended", card_deadline: null, is_virtual: false},
        {id: "planned:0", host_id: "", label: "预计槽位 1", accel: "L4", state: "planned", card_deadline: null, is_virtual: true},
      ],
      items: [
        {id: "f1", lane_id: "colab-a100-hot", kind: "failed", start_ts: now - 4 * 3600, end_ts: now - 3 * 3600, owner: "boss", project: "proj-a", job: "bad_run", accel: "A100", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
        {id: "e1", lane_id: "colab-t4-old", kind: "done", start_ts: now - 5 * 3600, end_ts: now - 4 * 3600, owner: "boss", project: "proj-a", job: "old_run", accel: "T4", est_switch_ts: null, over_budget: false, is_mine: true, redacted: false},
        {id: "q1", lane_id: "colab-a100-hot", kind: "queued", start_ts: now + 1800, end_ts: now + 3 * 3600, owner: "boss", project: "proj-a", job: "long_run", accel: "A100", est_switch_ts: now + 5400, over_budget: true, is_mine: true, redacted: false},
        {id: "r1", lane_id: "planned:0", kind: "queued", start_ts: now + 600, end_ts: now + 2 * 3600, owner: "bob", project: "", job: "", accel: "L4", est_switch_ts: now + 3600, over_budget: true, is_mine: false, redacted: true},
        {id: "r2", lane_id: "planned:0", kind: "done", start_ts: now - 2 * 3600, end_ts: now - 1800, owner: "", project: "", job: "", accel: "L4", est_switch_ts: null, over_budget: false, is_mine: false, redacted: true},
      ],
    };
    const CRich = mkCtx(ovSrc, richSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    page(CRich, "#/colab/mine/colab%3Aboss");
    const richNearGeom = run(CRich, 'COLAB_TL_GEOM["colab:boss"]');
    ok(richNearGeom && (richNearGeom.t1 - richNearGeom.t0) < 24 * 3600, `富场景默认近景应聚焦眼前任务（<24h）：${JSON.stringify(richNearGeom)}`);
    // 切「24 小时」档展示 3-5h 前的失败任务与已释放历史轨道
    run(CRich, 'colabTimelineSetMode("colab:boss", "day")');
    const hRich = el(CRich, "view").innerHTML;
    clean(hRich, "#1647 富场景中文");
    has(hRich, 'data-tl-kind="failed"');
    has(hRich, 'data-tl-switch="q1"');
    has(hRich, 'data-tl-over-budget="q1"');
    has(hRich, "换卡时刻");
    has(hRich, "超预算");
    has(hRich, "bob 的任务（已脱敏）");
    has(hRich, "他人任务（已脱敏）");
    has(hRich, 'fill="url(#hatch)"');
    // #1661 已释放历史轨道使用空心灰圆与「已释放」，在线热卡待命使用绿点与「待命」
    const mEndedLane = hRich.match(/<g class="colab-tl-lane-lbl is-ended" data-colab-tl-lane="colab-t4-old" data-tl-lane-state="ended"[\s\S]*?<\/g>/);
    ok(mEndedLane, "应渲染 ended 态历史轨道及其 is-ended 样式类");
    has(mEndedLane[0], 'fill="none" stroke="var(--muted)"', "ended 轨道圆点应为空心灰圆");
    ok(!mEndedLane[0].includes("var(--ok)"), "ended 轨道不得使用绿色圆点");
    has(mEndedLane[0], "已释放");
    ok(!mEndedLane[0].includes("空闲"), "ended 轨道不得显示「空闲」");
    const mIdleLane = hRich.match(/<g class="colab-tl-lane-lbl" data-colab-tl-lane="colab-l4-warm" data-tl-lane-state="idle"[\s\S]*?<\/g>/);
    ok(mIdleLane, "应渲染 idle 态在线热卡轨道");
    has(mIdleLane[0], 'fill="var(--ok)"', "在线热卡待命轨道应保留绿色圆点");
    has(mIdleLane[0], "待命");
    ok(!hRich.includes('data-tl-switch="r1"') && !hRich.includes('data-tl-over-budget="r1"'), "脱敏块不得渲染换卡或超预算标记");
    ok(!hRich.includes('data-drw="#/host-drw/planned:0"'), "虚拟槽位不得渲染主机下钻链接");
    ok(!hRich.includes(" / \n") && !hRich.includes(" ·  · "), "脱敏 tooltip 不得出现空白拼接");

    const CRichEn = mkCtx(ovSrc, richSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
    page(CRichEn, "#/colab/mine/colab%3Aboss");
    run(CRichEn, 'colabTimelineSetMode("colab:boss", "day")');
    const hRichEn = el(CRichEn, "view").innerHTML;
    clean(hRichEn, "#1647 富场景英文");
    const tlMatchEn = hRichEn.match(/<section class="colab-tl-sec"[\s\S]*?<\/section>/);
    ok(tlMatchEn, "英文模式应渲染时间线区块");
    const tlEnBody = tlMatchEn[0].split(richSnap.colab_pools[0].label).join("");
    ok(!/[\u4e00-\u9fff]/.test(tlEnBody), "英文模式时间线不应含裸中文：" + tlEnBody);
    has(tlEnBody, "Planned slot 1");
    has(tlEnBody, "Near");
    has(tlEnBody, "24h");
    has(tlEnBody, "7d");
    has(tlEnBody, "All");
    has(tlEnBody, 'aria-label="Timeline window"');
    has(tlEnBody, "Standby");
    has(tlEnBody, "Released");
    has(tlEnBody, "Card deadline");
    has(tlEnBody, "Card switch");
    has(tlEnBody, "Over budget");
    has(tlEnBody, "Drag to pan");
    // 英文空池零裸中文
    const CEmptyEn = mkCtx(ovSrc, emptySnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
    const hEmptyEn = page(CEmptyEn, "#/colab/mine/colab%3Aboss");
    const tlEmptyEn = (hEmptyEn.match(/<section class="colab-tl-sec"[\s\S]*?<\/section>/) || [""])[0].split(emptySnap.colab_pools[0].label).join("");
    ok(tlEmptyEn && !/[\u4e00-\u9fff]/.test(tlEmptyEn), "英文模式空池时间线不应含裸中文：" + tlEmptyEn);
    has(tlEmptyEn, "No running or queued jobs in this window");

    // 4. PR #1649 R2 / #1652 回归：排队区最快开跑提示覆盖超 50 项预览外排队 ETA
    const p2Snap = structuredClone(snap);
    const p2Pool = p2Snap.colab_pools[0];
    p2Pool.is_owner = false;
    p2Pool.waiting_total = 55;
    p2Pool.waiting = Array.from({length: 50}, (_, i) => ({
      job_id: 100 + i, pool_rank: i + 1, name: `bob_job_${i + 1}`, project: "proj-x",
      queue: "colab.txt", user: "bob", is_mine: false, status: "queued", eta_state: "waiting_grab", wait_s: 60,
    }));
    const amyStat = p2Pool.member_stats.find(m => m.user === "amy");
    amyStat.queued = 1;
    const amyStartTs = now + 1800;
    const p2Fetch = async u => {
      if (u.startsWith("api/colab/pools/colab:boss/queue")) {
        return {ok: true, status: 200, json: async () => ({
          items: [{job_id: 950, pool_rank: 51, name: "amy_tail_job", project: "proj-a", queue: "colab.txt", user: "amy", is_mine: true, status: "queued", est_start_ts: amyStartTs, wait_s: 300}],
          total: 55, offset: 50, limit: 50, has_more: false,
        })};
      }
      return {ok: true, status: 200, json: async () => structuredClone(p2Snap)};
    };
    const CP2 = mkCtx(ovSrc, p2Snap, {hash: "#/colab/shared/colab%3Aboss", filename: "overview.js", fetch: p2Fetch, me: amyMe});
    const hP2Before = page(CP2, "#/colab/shared/colab%3Aboss");
    const etaBefore = (hP2Before.match(/<span class="colab-q-myeta[\s\S]*?<\/span>/) || [""])[0];
    ok(etaBefore.includes("前 50 项外"), "qN>0 且本人任务在预览前 50 项外时应在排队区显示「前 50 项外」：" + etaBefore);
    ok(!etaBefore.includes("无排队"), "qN>0 时绝不得显示「无排队」：" + etaBefore);
    await run(CP2, 'loadColabQueueMore("colab:boss", {foldKey: "cpq:colab:boss"})');
    const hP2After = el(CP2, "view").innerHTML;
    const etaAfter = (hP2After.match(/<span class="colab-q-myeta[\s\S]*?<\/span>/) || [""])[0];
    const expEta = run(CP2, `tsHM(${amyStartTs})`);
    ok(etaAfter.includes(expEta), `分页加载出本人排队项后应立刻显示真实最快开跑时间 ${expEta}：${etaAfter}`);
    ok(!etaAfter.includes("前 50 项外") && !etaAfter.includes("无排队"), "加载后不应继续显示前 50 项外或无排队");

    // 英文模式 + qN>0 但无更多分页可拉（异常兜底，走排队空态行）
    const p2EnSnap = structuredClone(p2Snap);
    p2EnSnap.colab_pools[0].waiting = [];
    p2EnSnap.colab_pools[0].waiting_total = 0;
    const CP2En = mkCtx(ovSrc, p2EnSnap, {hash: "#/colab/shared/colab%3Aboss", filename: "overview.js", me: {...amyMe, lang: "en", resolved_lang: "en"}});
    const hP2En = page(CP2En, "#/colab/shared/colab%3Aboss");
    const etaEn = (hP2En.match(/<span class="colab-q-myeta[\s\S]*?<\/span>/) || [""])[0];
    ok(!/[\u4e00-\u9fff]/.test(etaEn), "英文模式排队区最快开跑提示不应含裸中文：" + etaEn);
    has(etaEn, "Unknown");
    ok(!etaEn.includes("None queued"), "qN>0 且无预览时英文应显示 Unknown 而非 None queued：" + etaEn);
  });

  ta("overview", "#1705 网页手工卡展示、收编载荷契约、禁用态、防重连点与已收编网页标签", async () => {
    const now = 1770000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"]};
    const manualMix = [
      {source: "cli", name: "manual-cli-t4", session_name: "manual-cli-t4", endpoint: "ep-cli-1", adoptable: true, accel: "T4", high_mem: false, status: "ACTIVE", host_id: "h-cli-1", instance_id: "inst-cli-1"},
      {source: "web", name: "?", session_name: "", endpoint: "m-s-kkb-usw4a0-3f8a9c1b", adoptable: true, accel: "L4", high_mem: true, status: "ACTIVE", host_id: null, instance_id: null},
      {source: "web", name: "?", session_name: "", endpoint: "demo-full", adoptable: false, accel: "T4", high_mem: false, status: "ACTIVE", host_id: null, instance_id: null},
    ];
    manualMix[0].actions = manualActions();
    manualMix[1].actions = manualActions();
    manualMix[2].actions = {adopt: blocked("已满额，暂不可收编")};
    const mkSnap = (poolOverrides = {}) => ({
      generated: now, hosts: [], projects: [], ephemeral_ended: [], colab_invitation_count: 0,
      colab_pools: [{
        pool_id: "colab:boss", owner: "boss", label: "Boss 池", members: ["boss"], shared: false, is_owner: true, actions: ownerActions(),
        max_concurrent: 2, effective_cap: 2, gpu_order: ["L4", "T4"], high_mem: false,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        provider_info: {online: true, reconciled: true, configured: true, guard_version: 1, sessions_complete: true, last_seen: now - 10},
        warm_cards_count: 1,
        warm_cards: [{host_id: "colab-web-1", instance_id: "i-web-1", session_name: "web-demo99aa88bb1122", adopted: true, attach_by: "endpoint", endpoint: "m-s-adopted-99aa88bb", accel: "T4", high_mem: false, state: "warm_idle"}],
        manual_sessions: structuredClone(manualMix),
        adoptable_sessions: [{name: "legacy-only-cli", accel: "T4", high_mem: false, host_id: "h-legacy"}],
        adoptable_sessions_count: 1,
        waiting: [], waiting_total: 0, job_counts: {queued: 0, running: 0, done: 0, failed: 0},
        member_stats: [{user: "boss", role: "owner", cu_total: 0, running: 0, queued: 0}],
        ...poolOverrides,
      }],
    });
    const adoptCalls = [];
    let releaseAdopt = null;
    let adoptResp = {ok: true, pool_id: "colab:boss", card: {}, absorbed: true};
    const stubFetch = async (u, opts) => {
      if (u === "api/colab/pools/colab:boss/adopt") {
        const body = JSON.parse(opts?.body || "{}");
        adoptCalls.push(body);
        if (releaseAdopt) await new Promise(r => { releaseAdopt = r; });
        return {ok: true, status: 200, json: async () => adoptResp};
      }
      if (u === "api/colab/pools/colab:boss/host") {
        return {ok: true, status: 200, json: async () => ({
          pool_id: "colab:boss", is_owner: true, provider_online: true, provider_status: "online",
          provider: {online: true, reconciled: true, configured: true, guard_version: 1},
          grab: {tasks: [], history: []},
          manual_sessions: structuredClone(manualMix),
          adoptable_sessions: [{name: "legacy-host-cli", accel: "T4"}],
        })};
      }
      return {ok: true, status: 200, json: async () => mkSnap()};
    };
    const C = mkCtx(ovSrc, mkSnap(), {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", fetch: stubFetch, me: bossMe});
    const h = page(C, "#/colab/mine/colab%3Aboss");
    clean(h, "#1705 池卡手工会话与网页热卡");
    // 1. manual_sessions 优先且不与 adoptable_sessions 相加；缺省或非数组回退旧字段
    ok(run(C, 'colabManualSessions(D.colab_pools[0]).length') === 3, "manual_sessions 存在时绝不与 adoptable_sessions 相加");
    ok(!h.includes("legacy-only-cli"), "存在 manual_sessions 时不得渲染旧 adoptable_sessions 项");
    ok(run(C, 'colabManualSessions({adoptable_sessions:[{name:"old-cli",accel:"T4"}]}).length') === 1, "manual_sessions 缺省时回退 adoptable_sessions");
    ok(run(C, 'colabManualSessions({manual_sessions:"bad",adoptable_sessions:[{name:"old-cli"}]}).length') === 1, "manual_sessions 非数组时回退 adoptable_sessions");
    // 2. 顶部直达行动条渲染网页/CLI 手工卡，底部常驻 Colab 实例区不重复渲染，已收编网页热卡带「网页」标
    ok(h.includes('data-colab-manual-banner="colab:boss"'), "存在手工会话时应渲染顶部直达行动条");
    const bannerPart = h.slice(h.indexOf('data-colab-manual-banner="colab:boss"'), h.indexOf('<div class="pool-ws-grid">'));
    const racksPart = h.slice(h.indexOf('data-colab-racks="colab:boss"'));
    has(bannerPart, "待收编手工实例 · 3 台");
    has(bannerPart, "可收编 2 台");
    has(bannerPart, "网页实例 · 3f8a9c1b");
    has(bannerPart, "L4 · 高内存");
    has(bannerPart, "已满额，暂不可收编");
    has(bannerPart, "收编入池");
    ok(h.indexOf('data-colab-manual-banner="colab:boss"') < h.indexOf('<div class="pool-ws-grid">'), "顶部直达行动条应位于池卡顶部工作区之前");
    ok(!racksPart.includes("data-colab-manual-src"), "底部 Colab 实例区不得重复渲染待收编手工卡");
    ok(!racksPart.includes('data-cfold="colab-racks:'), "底部 Colab 实例区不应再有折叠壳");
    has(racksPart, "网页实例 · 99aa88bb");
    const nmMatches = h.match(/<b class="(?:prc-nm|colab-manual-nm)"[^>]*>[^<]*<\/b>/g) || [];
    ok(nmMatches.length === 4 && nmMatches.every(x => !x.includes('title="?"') && !x.includes(">?<")),
      "网页手工卡与已收编网页热卡标题绝不显示 ?：" + nmMatches.join(" | "));
    ok(!h.includes("attach_by") && !h.includes("endpoint"), "页面不得暴露 attach_by/endpoint 内部术语");
    const webBtn = bannerPart.match(/<button[^>]*data-msrc="web"[^>]*data-ep="m-s-kkb-usw4a0-3f8a9c1b"[^>]*>/);
    ok(webBtn && !/data-(sname|hid|iid)=/.test(webBtn[0]), "网页手工卡按钮严禁携带 sname/hid/iid：" + (webBtn && webBtn[0]));
    const fullBtn = bannerPart.match(/<button[^>]*data-ep="demo-full"[^>]*>/);
    ok(fullBtn && fullBtn[0].includes("disabled"), "adoptable=false 的网页手工卡按钮应禁用");
    // 2b. 无手工会话时顶部直达行动条不渲染
    const emptySnap = mkSnap({manual_sessions: [], adoptable_sessions: [], adoptable_sessions_count: 0});
    const CEmpty = mkCtx(ovSrc, emptySnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe});
    const hEmpty = page(CEmpty, "#/colab/mine/colab%3Aboss");
    ok(!hEmpty.includes("data-colab-manual-banner"), "无手工会话时顶部直达行动条不得渲染");
    has(hEmpty, 'data-colab-racks="colab:boss"');
    ok(!hEmpty.includes('data-cfold="colab-racks:'), "无手工会话时 Colab 实例区仍常驻展开");
    // 3. 满额二次拦截 + 网页/CLI 载荷契约 + already_adopted + 防重连点
    await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"demo-full"})');
    ok(adoptCalls.length === 0, "adoptable=false 时直接调用也应拦截不发请求");
    releaseAdopt = true;
    const p1 = run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"m-s-kkb-usw4a0-3f8a9c1b", sname:"?", hid:"bad", iid:"bad"})');
    await Promise.resolve();
    const hBusy = el(C, "view").innerHTML;
    has(hBusy, "收编中…");
    const p2 = run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"m-s-kkb-usw4a0-3f8a9c1b"})');
    ok(adoptCalls.length === 1, "收编请求在途期间重复触发不应发第二次请求");
    adoptResp = {ok: true, pool_id: "colab:boss", card: {}, absorbed: true, already_adopted: true};
    const done = releaseAdopt;
    releaseAdopt = null;
    if (typeof done === "function") done();
    await Promise.all([p1, p2]);
    ok(JSON.stringify(Object.keys(adoptCalls[0])) === '["endpoint"]' && adoptCalls[0].endpoint === "m-s-kkb-usw4a0-3f8a9c1b",
      "网页手工卡收编请求体必须严格只传 {endpoint}：" + JSON.stringify(adoptCalls[0]));
    has(el(C, "view").innerHTML, "已在池 colab:boss 中");
    await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"cli", sname:"manual-cli-t4", ep:"ep-cli-1", hid:"h-cli-1", iid:"inst-cli-1"})');
    ok(adoptCalls[1].session_name === "manual-cli-t4" && adoptCalls[1].endpoint === "ep-cli-1" && adoptCalls[1].host_id === "h-cli-1" && adoptCalls[1].instance_id === "inst-cli-1",
      "CLI 手工卡收编应保留既有字段并带上 endpoint：" + JSON.stringify(adoptCalls[1]));
    // 4. 抢卡策略与设置供给端抽屉不再重复展示未收编手工卡（全站仅保留池主卡顶部直达行动条）
    run(C, 'nav("#/colab/grab/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hGrab = el(C, "drwp").innerHTML;
    clean(hGrab, "#1705 抢卡抽屉无重复手工会话");
    ok(!hGrab.includes("data-colab-manual-sec") && !hGrab.includes("data-colab-manual-src"), "抢卡抽屉不应重复展示未收编手工卡");
    run(C, 'nav("#/colab/edit/colab%3Aboss")');
    await new Promise(r => setTimeout(r, 15));
    const hEdit = el(C, "drwp").innerHTML;
    clean(hEdit, "#1705 设置抽屉无重复手工会话");
    ok(!hEdit.includes("data-colab-manual-sec") && !hEdit.includes("data-colab-manual-src"), "设置抽屉不应重复展示未收编手工卡");
    // 5. 英文模式零裸中文
    manualMix[2].actions.adopt.reason = "Pool full; can’t adopt yet";
    const CE = mkCtx(ovSrc, mkSnap({label: "Boss Pool"}), {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
    const hEn = page(CE, "#/colab/mine/colab%3Aboss");
    has(hEn, "Web runtime · 3f8a9c1b");
    has(hEn, "Pool full; can’t adopt yet");
    ok(!/[\u4e00-\u9fff]/.test(hEn.split("Boss Pool").join("")), "英文模式池卡不应含裸中文");
  });

  ta("overview", "#1675 20 分钟网页开卡引导、型号不匹配警示与池主内联二次确认停卡", async () => {
    const now = 1770000000;
    const bossMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"]};
    const memMe = {name: "amy", role: "user", role_name: "成员", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const makeManual = () => [
      {source: "cli", name: "manual-match-l4", session_name: "manual-match-l4", endpoint: "ep-match", adoptable: true, accel: "L4", high_mem: false, status: "ACTIVE", host_id: "h-m", instance_id: "i-m", queue_match: true, queue_targets_text: "", stoppable: true, actions: manualActions()},
      {source: "web", name: "?", session_name: "", endpoint: "ep-downgrade", adoptable: true, accel: "T4", high_mem: false, status: "ACTIVE", host_id: null, instance_id: null, queue_match: false, queue_targets_text: "A100 / L4", stoppable: true, actions: manualActions()},
      {source: "web", name: "?", session_name: "", endpoint: "ep-stopping", adoptable: false, accel: "T4", high_mem: false, status: "ACTIVE", host_id: null, instance_id: null, queue_match: false, queue_targets_text: "A100 / L4", actions: {adopt: blocked("手工实例正在停止"), stop: blocked("手工实例正在停止")}, stoppable: false, stop_pending: true},
    ];
    const mkSnap = ({isOwner = true, webGuide = {active: true, waited_s: 1380, since: now - 1380, targets: ["A100", "L4"], targets_text: "A100 / L4"}, manual = makeManual()} = {}) => ({
      generated: now, hosts: [], projects: [], ephemeral_ended: [], colab_invitation_count: 0,
      colab_pools: [{
        pool_id: "colab:boss", owner: "boss", label: "Boss Pool", members: ["boss", "amy"], shared: true, is_owner: isOwner,
        max_concurrent: 3, effective_cap: 3, gpu_order: ["A100", "L4"], high_mem: false,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        provider_info: {online: true, reconciled: true, configured: true, guard_version: 1, sessions_complete: true, last_seen: now - 5},
        warm_cards_count: 0, warm_cards: [],
        actions: isOwner ? ownerActions() : {}, manual_sessions: structuredClone(manual).map(x => isOwner ? x : {...x, actions: {}}),
        waiting: [], waiting_total: 0, job_counts: {queued: 1, running: 0, done: 0, failed: 0},
        member_stats: [{user: "boss", role: "owner", cu_total: 0, running: 0, queued: 1}, {user: "amy", role: "member", cu_total: 0, running: 0, queued: 0}],
        grab_progress: {
          active: true, lease_frozen: false, settings: {interval_s: 30, default_wait_h: 0},
          targets: [{accel: "A100", high_mem: false}, {accel: "L4", high_mem: false}],
          tasks: [{id: "t1", status: "waiting", job_name: "j1", project: "proj-a", targets: [{accel: "A100", high_mem: false}], try_count: 4, updated_at: now - 30}],
          web_guide: webGuide,
        },
      }],
    });
    const stopCalls = [];
    const pendingEps = new Set(["ep-stopping"]);
    let snapGen = now;
    let failNextStop = false;
    let recordPendingOnStop = true;
    let overview304 = false;
    let holdStop = null;
    const makeManualLive = () => makeManual().map(s => {
      const pend = pendingEps.has(s.endpoint);
      if (pend) return {...s, stop_pending: true, stoppable: false, actions: {adopt: blocked("手工实例正在停止"), stop: blocked("手工实例正在停止")}};
      return {...s, stop_pending: false, stoppable: true, actions: manualActions()};
    });
    const stubFetch = async (u, opts) => {
      if (u === "api/me") return {ok: true, status: 200, json: async () => bossMe};
      if (u === "api/colab/pools/colab:boss/manual/stop") {
        const body = JSON.parse(opts?.body || "{}");
        stopCalls.push(body);
        if (holdStop) await holdStop;
        if (failNextStop) { failNextStop = false; return {ok: false, status: 409, json: async () => ({error: "供给侧忙，稍后再试"})}; }
        if (recordPendingOnStop && body.endpoint) pendingEps.add(body.endpoint);
        snapGen += 1;
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", op_id: "op-1", pending: true, idempotent_replay: false, msg: "正在停止手工实例"})};
      }
      if (overview304) return {ok: false, status: 304, headers: {get: () => null}, json: async () => ({})};
      return {ok: true, status: 200, json: async () => ({...mkSnap({manual: makeManualLive()}), generated: snapGen})};
    };
    const C = mkCtx(ovSrc, mkSnap(), {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", fetch: stubFetch, me: bossMe});
    const h = page(C, "#/colab/mine/colab%3Aboss");
    clean(h, "#1675 池主视图");
    // 1. 20 分钟轻引导：池主可见、位于 grab-panel 内、含外链属性；未激活与成员视角不渲染
    const gpPart = h.slice(h.indexOf('data-colab-grab-panel="colab:boss"'));
    has(gpPart, 'data-colab-web-guide="colab:boss"');
    has(gpPart, "已持续等待 23 分钟未抢到 A100 / L4");
    has(gpPart, 'href="https://colab.research.google.com/#create=true"');
    has(gpPart, 'target="_blank"');
    has(gpPart, 'rel="noopener noreferrer"');
    has(gpPart, "去 Colab 网页开卡 ↗");
    const hNoGuide = page(mkCtx(ovSrc, mkSnap({webGuide: null}), {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: bossMe}), "#/colab/mine/colab%3Aboss");
    ok(!hNoGuide.includes("data-colab-web-guide"), "web_guide 为 null 时不渲染引导行");
    const hMem = page(mkCtx(ovSrc, mkSnap({isOwner: false}), {hash: "#/colab/shared/colab%3Aboss", filename: "overview.js", me: memMe}), "#/colab/shared/colab%3Aboss");
    clean(hMem, "#1675 成员视图");
    ok(!hMem.includes("data-colab-web-guide"), "共享池成员视角不渲染 20 分钟引导行");
    ok(!hMem.includes('data-cp-act="manual-stop-ask"'), "共享池成员视角不渲染停止按钮");
    // 2. 型号不匹配警示 + 收编降级 + 停止按钮样式区分 + stop_pending 禁用
    const matchAdopt = h.match(/<button[^>]*data-cp-act="adopt"[^>]*data-sname="manual-match-l4"[^>]*>/);
    ok(matchAdopt && matchAdopt[0].includes(" pri"), "queue_match=true 时收编按钮保持 pri");
    const downAdopt = h.match(/<button[^>]*data-cp-act="adopt"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(downAdopt && !downAdopt[0].includes(" pri") && downAdopt[0].includes('title="当前排队任务无法使用此型号'), "queue_match=false 时收编按钮降级为次按钮并带 title");
    has(h, "与排队所需 A100 / L4 不匹配");
    const matchStop = h.match(/<button[^>]*data-cp-act="manual-stop-ask"[^>]*data-sname="manual-match-l4"[^>]*>([^<]*)<\/button>/);
    ok(matchStop && !matchStop[0].includes("danger") && matchStop[1] === "停止", "匹配卡停止按钮应为轻次按钮「停止」");
    const downStop = h.match(/<button[^>]*data-cp-act="manual-stop-ask"[^>]*data-ep="ep-downgrade"[^>]*>([^<]*)<\/button>/);
    ok(downStop && downStop[0].includes("danger") && downStop[1] === "停止实例", "不匹配卡停止按钮应为轻危红框「停止实例」");
    const pendAdopt = h.match(/<button[^>]*data-cp-act="adopt"[^>]*data-ep="ep-stopping"[^>]*>/);
    ok(pendAdopt && pendAdopt[0].includes("disabled"), "stop_pending 卡收编按钮应禁用");
    has(h, "停止中…");
    // 3. 内联二次确认 -> 取消不发请求 -> 确认停卡（失败恢复 -> 成功进入停止中互斥）
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    const hAsk = el(C, "view").innerHTML;
    has(hAsk, "确认停掉此手工实例？");
    has(hAsk, "确认停止");
    await run(C, 'colabPoolAct("manual-stop-cancel", {cpid:"colab:boss"})');
    ok(!el(C, "view").innerHTML.includes("data-colab-manual-stop-confirm") && stopCalls.length === 0, "取消内联确认不应发请求");
    failNextStop = true;
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    ok(stopCalls.length === 1 && JSON.stringify(stopCalls[0]) === '{"endpoint":"ep-downgrade"}', "网页卡停止请求体必须严格只传 {endpoint}");
    const hAfterFail = el(C, "view").innerHTML;
    const retryStop = hAfterFail.match(/<button[^>]*data-cp-act="manual-stop-ask"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(retryStop && !retryStop[0].includes("disabled"), "停止请求失败后应恢复按钮可用");
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    const hStopping = el(C, "view").innerHTML;
    const disAfterGo = hStopping.match(/<button[^>]*data-cp-act="adopt"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(disAfterGo && disAfterGo[0].includes("disabled"), "提交停卡 pending 后收编按钮应保持禁用");
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    ok(stopCalls.length === 2, "停止在途期间不得重复发起停止");
    // CLI 停止载荷只传 {session_name, endpoint?}
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match", hid:"h-m", iid:"i-m"})');
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match", hid:"h-m", iid:"i-m"})');
    ok(JSON.stringify(stopCalls[2]) === '{"session_name":"manual-match-l4","endpoint":"ep-match"}', "CLI 卡停止载荷不应带 host_id/instance_id");
    // 3b. 回归 1：停卡受理后若权威快照回执失败（stop_pending: false, stoppable: true），按钮必须立即恢复可重试
    await run(C, 'poll()');
    ok(!run(C, 'COLAB_MANUAL_STOPPING["colab:boss:web:ep-downgrade"]'), "新权威快照反映 stop_pending: true 后应清除本地过渡态并交由后端驱动");
    const stillPendStop = el(C, "view").innerHTML.match(/<button[^>]*data-cp-act="adopt"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(stillPendStop && stillPendStop[0].includes("disabled"), "权威 stop_pending: true 期间收编按钮仍应禁用");
    pendingEps.delete("ep-downgrade");
    snapGen += 1;
    await run(C, 'poll()');
    const hRecovered = el(C, "view").innerHTML;
    const recStop = hRecovered.match(/<button[^>]*data-cp-act="manual-stop-ask"[^>]*data-ep="ep-downgrade"[^>]*>/);
    const recAdopt = hRecovered.match(/<button[^>]*data-cp-act="adopt"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(recStop && !recStop[0].includes("disabled"), "供给端停卡失败回执后应解除「停止中…」并恢复停止按钮可重试");
    ok(recAdopt && !recAdopt[0].includes("disabled"), "供给端停卡失败回执后收编按钮也应恢复可用");
    // 3c. 回归 1b：304 未更新快照期间保留本地过渡态；第一轮新权威快照直接返回 stop_pending: false 也立刻释放
    recordPendingOnStop = false;
    overview304 = true;
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"ep-downgrade"})');
    await run(C, 'poll()');
    ok(!!run(C, 'COLAB_MANUAL_STOPPING["colab:boss:web:ep-downgrade"]'), "304 未更新快照时不应误清本地停卡过渡态");
    overview304 = false;
    await run(C, 'poll()');
    ok(!run(C, 'COLAB_MANUAL_STOPPING["colab:boss:web:ep-downgrade"]'), "新权威快照直接返回 stop_pending: false 时应立即清除本地过渡态");
    const recFast = el(C, "view").innerHTML.match(/<button[^>]*data-cp-act="manual-stop-ask"[^>]*data-ep="ep-downgrade"[^>]*>/);
    ok(recFast && !recFast[0].includes("disabled"), "跳过中间态直接返回 stop_pending: false 后按钮应恢复可重试");
    // 3d. 回归 2：colabQueueView() 清理队列分页缓存时不得误删 sending 停卡状态，保持双向互斥
    pendingEps.delete("ep-match");
    snapGen += 1;
    await run(C, 'poll()');
    let releaseStop = null;
    holdStop = new Promise(res => { releaseStop = res; });
    recordPendingOnStop = true;
    await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match"})');
    const stopP = run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match"})');
    await Promise.resolve();
    ok(run(C, 'COLAB_MANUAL_STOPPING["colab:boss:cli:manual-match-l4:ep-match"]') === "sending", "请求往返期间应处于 sending 状态");
    run(C, 'COLAB_Q_MORE["colab:boss"] = {items: [], total: 2, hasMore: false, loading: false, fullFromZero: false, snapGen: D.generated, wantCount: 0}; colabQueueView(D.colab_pools[0]);');
    ok(!run(C, 'COLAB_Q_MORE["colab:boss"]'), "colabQueueView 缩回首屏应正常清理分页缓存");
    ok(run(C, 'COLAB_MANUAL_STOPPING["colab:boss:cli:manual-match-l4:ep-match"]') === "sending", "colabQueueView 清理分页缓存时不得误删 sending 停卡状态");
    const hSending = el(C, "view").innerHTML;
    const sendAdopt = hSending.match(/<button[^>]*data-cp-act="adopt"[^>]*data-sname="manual-match-l4"[^>]*>/);
    ok(sendAdopt && sendAdopt[0].includes("disabled"), "sending 期间收编按钮应保持互斥禁用");
    ok(hSending.includes("停止中…"), "sending 期间停止按钮应保持禁用");
    const callsBeforeDup = stopCalls.length;
    await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match"})');
    await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"cli", sname:"manual-match-l4", ep:"ep-match"})');
    ok(stopCalls.length === callsBeforeDup, "sending 期间不得重复发起停止或收编");
    releaseStop();
    holdStop = null;
    await stopP;
    await run(C, 'poll()');
    // 4. 英文模式零裸中文
    const CE = mkCtx(ovSrc, mkSnap({manual: makeManual().map(x => x.stop_pending ? {...x, actions: {adopt: blocked("Stopping")}} : x)}), {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: {...bossMe, lang: "en", resolved_lang: "en"}});
    const hEn = page(CE, "#/colab/mine/colab%3Aboss");
    has(hEn, "Open Colab web ↗");
    has(hEn, "Stop runtime");
    has(hEn, "Stopping…");
    ok(!/[\u4e00-\u9fff]/.test(hEn.split("Boss Pool").join("")), "英文模式 #1675 界面不应含裸中文");
  });

  ta("overview", "#1800 手工卡收编与停卡按钮及操作入口按池主能力收敛", async () => {
    const now = 1770000000;
    const ownerMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"]};
    const memMe = {name: "amy", role: "user", role_name: "成员", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const adminJoinedMe = {name: "ops", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"]};
    const obsMe = {name: "adm", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"]};
    const roOwnerMe = {...ownerMe, write: false};
    const makeManual = () => [
      {source: "cli", name: "manual-cli-l4", session_name: "manual-cli-l4", endpoint: "ep-cli", adoptable: true, accel: "L4", high_mem: false, status: "ACTIVE", host_id: "h-c", instance_id: "i-c", queue_match: true, queue_targets_text: "", stoppable: true, actions: manualActions()},
      {source: "web", name: "?", session_name: "", endpoint: "m-s-web-11223344", adoptable: true, accel: "T4", high_mem: false, status: "ACTIVE", host_id: null, instance_id: null, queue_match: false, queue_targets_text: "L4", stoppable: true, actions: manualActions()},
    ];
    const mkSnap = (poolOverrides = {}, members = ["boss", "amy", "ops"]) => ({
      generated: now, hosts: [], projects: [], ephemeral_ended: [], colab_invitation_count: 0,
      colab_pools: [{
        pool_id: "colab:boss", owner: "boss", label: "Boss Pool", members, shared: members.length > 1, is_owner: true,
        max_concurrent: 3, effective_cap: 3, gpu_order: ["L4"], high_mem: false,
        provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
        provider_info: {online: true, reconciled: true, configured: true, guard_version: 1, sessions_complete: true, last_seen: now - 5},
        warm_cards_count: 0, warm_cards: [],
        actions: ownerActions(), manual_sessions: structuredClone(makeManual()),
        waiting: [], waiting_total: 0, job_counts: {queued: 0, running: 0, done: 0, failed: 0},
        member_stats: members.map(u => ({user: u, role: u === "boss" ? "owner" : "member", cu_total: 0, running: 0, queued: 0})),
        ...poolOverrides,
      }],
    });
    const reqs = [];
    const mkFetch = snap => async (u, opts) => {
      if (u.endsWith("/adopt") || u.endsWith("/manual/stop")) {
        reqs.push({u, body: JSON.parse(opts?.body || "{}")});
        return {ok: true, status: 200, json: async () => ({ok: true, pool_id: "colab:boss", pending: true, msg: "ok"})};
      }
      return {ok: true, status: 200, json: async () => snap};
    };

    // 1. 池主（可写）正常看到并可触发收编与停卡
    const ownerSnap = mkSnap();
    const COwn = mkCtx(ovSrc, ownerSnap, {hash: "#/colab/mine/colab%3Aboss", filename: "overview.js", me: ownerMe, fetch: mkFetch(ownerSnap)});
    const hOwn = page(COwn, "#/colab/mine/colab%3Aboss");
    has(hOwn, 'data-colab-manual-banner="colab:boss"');
    has(hOwn, 'data-cp-act="adopt"');
    has(hOwn, 'data-cp-act="manual-stop-ask"');
    ok(run(COwn, 'colabAllowed(D.colab_pools[0], "edit_config")') === true, "可写池主 编辑资格应为 true");
    await run(COwn, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
    await run(COwn, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
    await run(COwn, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
    ok(reqs.length === 2, "池主触发收编与停卡应正常发出 2 个请求");

    // 2. 普通共享池成员：保留只读信息，不显示收编/停卡按钮且操作入口拦截
    const denyCases = [
      {label: "普通共享池成员", me: memMe, hash: "#/colab/shared/colab%3Aboss", over: {is_owner: false, role: "member"}, expectBanner: true},
      {label: "已加入共享池的管理员", me: adminJoinedMe, hash: "#/colab/shared/colab%3Aboss", over: {is_owner: false, role: "member"}, expectBanner: true},
      {label: "未加入管理员观察者", me: obsMe, hash: "#/colab/shared/colab%3Aboss", over: {is_owner: false, role: "observer", readonly: true, can_manage: false}, expectBanner: false},
      {label: "全站只读状态（池主）", me: roOwnerMe, hash: "#/colab/mine/colab%3Aboss", over: {is_owner: true}, expectBanner: true},
      {label: "对象级只读状态（池主）", me: ownerMe, hash: "#/colab/mine/colab%3Aboss", over: {is_owner: true, readonly: true, can_manage: false}, expectBanner: true},
    ];
    for (const c of denyCases) {
      reqs.length = 0;
      const snap = mkSnap({...c.over, actions: {}});
      for (const item of snap.colab_pools[0].manual_sessions) item.actions = {};
      const C = mkCtx(ovSrc, snap, {hash: c.hash, filename: "overview.js", me: c.me, fetch: mkFetch(snap)});
      const h = page(C, c.hash);
      clean(h, `#1800 ${c.label}`);
      if (c.expectBanner) {
        has(h, 'data-colab-manual-banner="colab:boss"');
        has(h, "manual-cli-l4");
        has(h, "11223344");
      } else {
        ok(!h.includes("data-colab-manual-banner"), `${c.label} 不应渲染手工实例横幅`);
      }
      ok(!h.includes('data-cp-act="adopt"'), `${c.label} 不得显示收编按钮`);
      ok(!h.includes('data-cp-act="manual-stop-ask"'), `${c.label} 不得显示停卡按钮`);
      ok(!h.includes('data-cp-act="manual-stop-go"'), `${c.label} 不得显示确认停卡按钮`);
      ok(!h.includes("colab-manual-act"), `${c.label} 不得渲染手工操作按钮栏`);
      ok(run(C, 'colabAllowed(D.colab_pools[0], "edit_config")') === false, `${c.label} 编辑资格应为 false`);
      await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"cli", sname:"manual-cli-l4", ep:"ep-cli"})');
      await run(C, 'colabPoolAct("adopt", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
      await run(C, 'colabPoolAct("manual-stop-ask", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
      await run(C, 'colabPoolAct("manual-stop-go", {cpid:"colab:boss", msrc:"web", ep:"m-s-web-11223344"})');
      ok(reqs.length === 0, `${c.label} 直接调用 colabPoolAct 也不得发出收编或停卡请求`);
    }
  });

  t("overview", "#1813 侧栏 Colab 红点仅计池主与待接受邀请，核对提示与手工卡按短码对照且非池主不泄露", () => {
    const now = 1770000000;
    const ownerMe = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"]};
    const sharedBadPool = {
      pool_id: "colab:peer", owner: "peer", label: "Peer Pool", members: ["peer", "alice"], shared: true, is_owner: false,
      max_concurrent: 2, effective_cap: 2, gpu_order: ["T4"], high_mem: false,
      provider_online: false, provider_status: "offline", provider_frozen: true, lease_frozen: false,
      supply_alert: "offline", managed_unconfirmed: 2,
      balance: 3, rate: 5, active: 1, updated: now - 10, sync_stale: false,
      pre_open: true, expire_at: now + 86400, effective_expire_at: now + 86400, lots: [{left: 3, exp: now + 86400}],
      grab_attention: {tripped: true, needs_reconcile: true, frozen: false, paused: false, paused_only: false, count: 2, title: "有 Colab 实例需确认", msg: "有实例需要池主确认归属"},
      grab_progress: {
        active: true, lease_frozen: false, has_reconcile_block: true, has_reconcile_attention: true,
        targets: [{accel: "T4", high_mem: false}], next_check_at: null, rate_limit_until: null, tier_cool: {}, ineligible_tiers: {},
        tasks: [{
          id: "cg-peer", status: "needs_reconcile", job_name: "j_peer", project: "proj-a",
          targets: [{accel: "T4", high_mem: false}], try_count: 1, err_count: 0,
          reconciling_quiet: false, last_reason: "anonymous_endpoint",
          last_note: "有实例需要池主确认归属，确认后才能继续申请",
          manual_accel: "T4", manual_endpoint_short: "deadbeef",
        }],
      },
      manual_sessions: [{
        source: "web", name: "?", session_name: "", adoptable: false, accel: "T4", high_mem: false, status: "ACTIVE",
        queue_match: true, queue_targets_text: "", endpoint_short: "deadbeef",
      }],
    };
    const sharedPeer2 = {
      ...structuredClone(sharedBadPool),
      pool_id: "colab:peer2", owner: "peer2", label: "Peer Pool 2", members: ["peer2", "alice"],
    };
    // 1. 仅他人共享池存在抢卡待核对/供给离线/低余额/即将到期：侧栏红点必须为 0；带 2 个待接受邀请时仅计 2
    const CMem = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [sharedBadPool, sharedPeer2], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Apeer", filename: "overview.js", me: ownerMe});
    ok(run(CMem, "colabNavAlerts()") === 0, "他人共享池存在 grab_attention/供给故障/低余额/到期时不得计入侧栏红点");
    ok(run(CMem, "D.colab_invitation_count = 2; colabNavAlerts()") === 2, "待接受邀请仍应照常计入侧栏红点");
    // 进共享池页后切换栏圆点与池内只读状态条仍照常展示，且非池主不泄露短码对照标签
    const hMem = page(CMem, "#/colab/shared/colab%3Apeer");
    clean(hMem, "#1813 共享池非池主视图");
    has(hMem, "ent-sw-dot-bad", "共享池切换栏异常圆点应照常展示");
    has(hMem, "colab-grab-panel", "共享池内部抢卡状态区应照常展示");
    has(hMem, "有实例需要池主确认归属");
    ok(!hMem.includes("data-colab-short") && !hMem.includes("deadbeef"), "非池主视图不得渲染核对短码或实例短码");
    // 2. 池主本人管理池：grab_attention + 供给故障 + 低余额 + 到期 + 邀请均照常计入红点
    const ownPool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice Pool", members: ["alice", "peer"], shared: true, is_owner: true,
      max_concurrent: 2, effective_cap: 2, gpu_order: ["A100"], high_mem: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5},
      balance: 5, rate: 1, active: 1, updated: now - 10, sync_stale: false,
      pre_open: true, expire_at: now + 86400, effective_expire_at: now + 86400, lots: [{left: 5, exp: now + 86400}],
      warm_cards: [], manual_online: [], waiting: [], waiting_total: 0,
      grab_attention: {tripped: false, needs_reconcile: true, frozen: false, paused: false, paused_only: false, count: 1, title: "有 Colab 实例需确认", msg: "申请 A100 期间新出现未命名的网页实例（T4 · a1b2c3d4）"},
      grab_progress: {
        active: true, lease_frozen: false, has_reconcile_block: true, has_reconcile_attention: true,
        targets: [{accel: "A100", high_mem: false}], next_check_at: null, rate_limit_until: null, tier_cool: {}, ineligible_tiers: {},
        tasks: [{
          id: "cg-own", status: "needs_reconcile", job_name: "j_own", project: "proj-a",
          targets: [{accel: "A100", high_mem: false}], try_count: 1, err_count: 0,
          reconciling_quiet: false, last_reason: "anonymous_endpoint",
          last_note: "申请 A100 期间新出现未命名的网页实例（T4 · a1b2c3d4），无法确认是本次申请的还是池主手动开的。请池主确认归属（收编或停掉）后点「重新核对」",
          manual_accel: "T4", manual_endpoint_short: "a1b2c3d4",
        }],
      },
      manual_sessions: [
        {
          source: "web", name: "?", session_name: "", endpoint: "m-s-kkb-usw4a0-a1b2c3d4", endpoint_short: "a1b2c3d4",
          adoptable: true, accel: "T4", high_mem: false, status: "ACTIVE", queue_match: false, queue_targets_text: "A100", stoppable: true, actions: manualActions(),
        },
        {
          source: "cli", name: "manual-cli-l4", session_name: "manual-cli-l4", endpoint: "ep-cli-long-99887766", endpoint_short: "99887766",
          adoptable: true, accel: "L4", high_mem: false, status: "ACTIVE", queue_match: true, queue_targets_text: "", stoppable: true, actions: manualActions(),
        },
      ],
    };
    const COwn = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [ownPool, sharedBadPool], colab_invitation_count: 1}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: ownerMe});
    // 邀请 1 + 抢卡 1 + 低余额 1 + 到期 1 = 4（sharedBadPool 计 0）
    ok(run(COwn, "colabNavAlerts()") === 4, `池主告警+邀请应计 4（共享池计 0），实际 ${run(COwn, "colabNavAlerts()")}`);
    const hOwn = page(COwn, "#/colab/mine/colab%3Aalice");
    clean(hOwn, "#1813 池主核对与短码对照");
    has(hOwn, 'data-colab-short="a1b2c3d4"', "池主视图应在待核对任务与网页实例展示相同短码");
    has(hOwn, "T4 · a1b2c3d4");
    has(hOwn, "网页实例 · a1b2c3d4");
    has(hOwn, 'data-colab-short="99887766"', "池主视图应在 CLI 手工卡展示短码标签");
    ok(!hOwn.includes("endpoint") && !hOwn.includes("attach_by"), "页面不得暴露 endpoint/attach_by 内部术语");
    // 抢卡抽屉同样可通过 grab_progress.tasks 回查短码对照标签
    run(COwn, 'CGRAB = {pid: "colab:alice", loading: false, busy: false, err: null, note: null, cfg: null, data: {pool_id: "colab:alice", is_owner: true, targets: [{accel: "A100", high_mem: false}], provider: {online: true, reconciled: true}, grab_progress: D.colab_pools[0].grab_progress, grab: {lease_frozen: false, tasks: [{id: "cg-own", status: "needs_reconcile", job_name: "j_own", reconciling_quiet: false, try_count: 1, err_count: 0, last_note: "请确认归属后点「重新核对」"}]}}}');
    const drwOwn = run(COwn, 'colabGrabDrawer("colab:alice")');
    has(drwOwn, 'data-colab-short="a1b2c3d4"', "池主抢卡抽屉应展示核对冲突短码标签");
    has(drwOwn, "T4 · a1b2c3d4");
    // 英文模式零裸中文
    const CE = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...ownPool, label: "Alice Pool", grab_progress: {...ownPool.grab_progress, tasks: [{...ownPool.grab_progress.tasks[0], last_note: "Check runtime ownership"}]}}], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: {...ownerMe, lang: "en", resolved_lang: "en"}});
    const hOwnEn = page(CE, "#/colab/mine/colab%3Aalice");
    has(hOwnEn, 'data-colab-short="a1b2c3d4"');
    has(hOwnEn, "Web runtime · a1b2c3d4");
    has(hOwnEn, 'data-colab-short="99887766"');
  });
  t("overview", "#1991 管理员成员角色识别、grab_attention 按钮分级、自动同步未就绪与低余额保护线警示", () => {
    const now = 1770000000;
    const basePool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice 池", members: ["alice", "boss"], shared: true,
      max_concurrent: 1, effective_cap: 1, gpu_order: ["T4"], high_mem: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      effective_require_drive_sync: true, require_drive_sync: true,
      drive_share_protocol: 1, drive_scope_level: "full", drive_share_ready: true, sync_protocol: 1, drive_sync_ready: false,
      balance: 20, min_balance_cu: 25, rate: 0, updated: now - 30,
      warm_cards: [], manual_online: [], manual_sessions: [], waiting: [], waiting_total: 0,
      grab_progress: {active: false, lease_frozen: false, has_reconcile_block: false, has_reconcile_attention: false, targets: [{accel: "T4", high_mem: false}], tasks: []},
      grab_attention: {tripped: false, needs_reconcile: false, frozen: false, paused: true, paused_only: true, count: 1, title: "自动申请已暂停", msg: "自动申请已暂停，等待池主核对处理"},
    };
    const adminMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "admin"]};
    const ownerMe = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"]};
    const memberPool = {...basePool, is_owner: false, role: "member", readonly: true};
    const obsPool = {...basePool, is_owner: false, role: "observer", readonly: true};
    const ownerPool = {...basePool, is_owner: true, role: "owner", readonly: false, grab_attention: {...basePool.grab_attention, msg: "可随时打开自动申请状态抽屉查看原因并恢复"}};
    const CM = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [memberPool], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me: adminMe});
    ok(run(CM, "colabIsObserver(D.colab_pools[0])") === false, "管理员+共享池正式成员在 readonly 下不应被误判为观察者");
    const hMem = page(CM, "#/colab");
    clean(hMem, "#1991 管理员正式成员视角");
    has(hMem, "查看详情", "非池主成员 grab_attention 应显示「查看详情」");
    ok(!hMem.includes("查看与恢复") && !hMem.includes('btn mini-btn pri" data-drw="#/colab/grab/colab%3Aalice"'), "非池主成员不得显示主操作「查看与恢复」");
    has(hMem, "自动同步待池主开启", "要求自动同步但未就绪时成员副行不得误标绿色就绪");
    ok(!hMem.includes('data-colab-drive-badge="colab:alice"'), "自动同步未就绪时成员副行不得渲染就绪徽标");
    has(hMem, "已触及保护线", "余额低于保护线时资源卡应提示");
    has(hMem, "已触及低余额保护线（25.0 CU）", "余额低于保护线时卡头副行应提示");
    has(hMem, 'colab-cu-strip is-low');
    run(CM, 'nav("#/colab/edit/colab%3Aalice")');
    ok(!el(CM, "drwp").innerHTML.includes('data-drw="#/colab/edit/colab%3Aalice/members"'), "非池主编辑抽屉不应再包含死分支成员入口按钮");
    const CObs = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [obsPool], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me: adminMe});
    ok(run(CObs, "colabIsObserver(D.colab_pools[0])") === true, "role=observer 应判定为观察者");
    const hObs = page(CObs, "#/colab");
    ok(!hObs.includes('data-drw="#/colab/grab/colab%3Aalice">查看详情</button>') && !hObs.includes("查看与恢复"), "观察者应隐藏 grab_attention 抽屉按钮");
    const COwn = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [ownerPool], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me: ownerMe});
    const hOwn = page(COwn, "#/colab");
    has(hOwn, 'btn mini-btn pri" data-drw="#/colab/grab/colab%3Aalice">查看与恢复</button>', "池主应保留「查看与恢复」主按钮");
    const safePool = {...memberPool, balance: 30, min_balance_cu: 25};
    const CSafe = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [safePool], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me: adminMe});
    const hSafe = page(CSafe, "#/colab");
    ok(!hSafe.includes("已触及保护线") && !hSafe.includes("已触及低余额保护线"), "余额高于保护线不应误报警");
    const CE = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...memberPool, label: "Alice Pool"}], colab_invitation_count: 0}, {hash: "#/colab", filename: "overview.js", me: {...adminMe, lang: "en", resolved_lang: "en"}});
    const hMemEn = page(CE, "#/colab");
    has(hMemEn, "Details");
    has(hMemEn, "Auto-sync awaiting owner setup");
    has(hMemEn, "Floor reached");
    has(hMemEn, "Low balance floor reached (25.0 CU)");
  });
  ta("overview", "非池主脱敏收编提示、自动退避重试与部分/全池暂停区分", async () => {
    const now = 1770000000;
    const ownerMe = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"]};
    const memMe = {name: "bob", role: "user", role_name: "普通用户", account: true, admin: false, write: true, ops: false, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"]};
    const basePool = {
      pool_id: "colab:alice", owner: "alice", label: "Alice 池", members: ["alice", "bob"], shared: true,
      max_concurrent: 2, effective_cap: 2, gpu_order: ["T4"], high_mem: false,
      provider_online: true, provider_status: "online", provider_frozen: false, lease_frozen: false,
      provider_info: {online: true, reconciled: true, configured: true, last_seen: now - 5},
      balance: 20, rate: 0, updated: now - 10, warm_cards: [], manual_online: [], waiting: [], waiting_total: 0,
      grab_progress: {active: false, lease_frozen: false, has_reconcile_block: false, has_reconcile_attention: false, targets: [{accel: "T4", high_mem: false}], tasks: []},
      manual_sessions: [{source: "web", name: "?", session_name: "", adoptable: true, accel: "T4", high_mem: false, status: "ACTIVE",
        actions: {adopt: {...blocked("仅池主可收编"), visible: false, reason_code: "owner_only"}}, queue_match: true, queue_targets_text: ""}],
    };
    // 1. 非池主视角脱敏 endpoint 但保留 adoptable=true：不再误报「暂不可收编」与「可收编 0 台」
    const CMem = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...basePool, is_owner: false, role: "member", readonly: true}], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me: memMe});
    const hMem = page(CMem, "#/colab/shared/colab%3Aalice");
    has(hMem, "仅池主可收编");
    ok(!hMem.includes("暂不可收编") && !hMem.includes("可收编 0 台"), "非池主面对后端 adoptable=true 的网页卡不应误报不可收编或可收编 0 台");
    ok(!hMem.includes('data-cp-act="adopt"'), "非池主不得渲染收编按钮");
    const CMemEn = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...basePool, label: "Alice Pool", is_owner: false, role: "member", readonly: true}], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me: {...memMe, lang: "en", resolved_lang: "en"}});
    has(page(CMemEn, "#/colab/shared/colab%3Aalice"), "Owner only");
    // 2. 池主真缺 endpoint 时仍禁用按钮并提示「暂不可收编」，直接调用也拦截
    let adoptSent = 0;
    const COwnMiss = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...basePool, actions: ownerActions(), manual_sessions: basePool.manual_sessions.map(x => ({...x, actions: {adopt: blocked("暂不可收编")}})), is_owner: true, role: "owner", readonly: false}], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: ownerMe, fetch: async u => { if (String(u).includes("/adopt")) adoptSent += 1; return {ok: true, status: 200, json: async () => ({ok: true})}; }});
    const hOwnMiss = page(COwnMiss, "#/colab/mine/colab%3Aalice");
    has(hOwnMiss, "暂不可收编");
    ok(/data-cp-act="adopt"[^>]*disabled/.test(hOwnMiss), "池主缺 endpoint 时收编按钮应禁用");
    await run(COwnMiss, 'colabPoolAct("adopt", {cpid:"colab:alice", msrc:"web", ep:""})');
    // 3. 纯自动退避重试：不打红牌、不标需恢复、侧栏红点为 0
    const backoffPool = {
      ...basePool, is_owner: true, role: "owner", readonly: false, manual_sessions: [], grab_attention: null,
      grab_progress: {
        active: true, lease_frozen: false, has_reconcile_block: false, has_reconcile_attention: false,
        targets: [{accel: "T4", high_mem: false}], next_check_at: now + 300, rate_limit_until: null, tier_cool: {}, ineligible_tiers: {},
        tasks: [{id: "t-bo", status: "waiting", job_name: "j_bo", project: "p", targets: [{accel: "T4", high_mem: false}], try_count: 3, err_count: 3, backoff_stage: 1, trip_kind: null, next_retry_at: now + 300, last_note: "连续 3 次未开卡，稍后自动重试"}],
      },
    };
    const CBo = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [backoffPool], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: ownerMe});
    const hBo = run(CBo, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(hBo, "自动退避重试中");
    has(hBo, "自动重试 ");
    ok(!hBo.includes("is-bad") && !hBo.includes("b-bad") && !hBo.includes("需恢复"), "自动退避重试不应标红或显示需恢复");
    ok(run(CBo, "colabNavAlerts()") === 0, "纯自动退避重试不得触发侧栏红点");
    run(CBo, 'CGRAB = {pid: "colab:alice", loading: false, busy: false, err: null, note: null, cfg: null, data: {pool_id: "colab:alice", is_owner: true, targets: [{accel: "T4", high_mem: false}], provider: {online: true, reconciled: true}, grab_progress: D.colab_pools[0].grab_progress, grab: {lease_frozen: false, tasks: D.colab_pools[0].grab_progress.tasks}}}');
    const drwBo = run(CBo, 'colabGrabDrawer("colab:alice")');
    has(drwBo, "自动退避重试中");
    ok(!drwBo.includes("grab-att"), "抽屉中自动退避重试不应加 grab-att 红框");
    // 4. 部分暂停（硬熔断 + 正常 waiting）与全池硬停摆区分（含英文）
    const partialPool = {
      ...basePool, is_owner: true, role: "owner", readonly: false, manual_sessions: [],
      grab_attention: {tripped: true, tripped_count: 1, waiting_count: 1, auto_backoff_count: 0, account_blocked: false, needs_reconcile: false, frozen: false, paused: false, paused_only: false, count: 1, title: "部分抢卡任务已暂停", msg: "请池主重新授权 Colab"},
      grab_progress: {
        active: true, lease_frozen: false, has_reconcile_block: false, has_reconcile_attention: false,
        targets: [{accel: "T4", high_mem: false}], next_check_at: now + 74, rate_limit_until: null, tier_cool: {}, ineligible_tiers: {},
        tasks: [
          {id: "t-a", status: "tripped", job_name: "j_a", project: "p", targets: [{accel: "T4", high_mem: false}], try_count: 3, err_count: 3, backoff_stage: 0, trip_kind: "auth", last_err: "授权失效"},
          {id: "t-b", status: "waiting", job_name: "j_b", project: "p", targets: [{accel: "T4", high_mem: false}], try_count: 1, err_count: 0, backoff_stage: 0, trip_kind: null, next_retry_at: now + 74},
        ],
      },
    };
    const CPart = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [partialPool], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: ownerMe});
    const hPart = run(CPart, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(hPart, "部分抢卡任务已暂停");
    has(hPart, "1 条待处理");
    has(hPart, "其他任务下次检查");
    has(hPart, 'data-cgrab-lbl="其他任务下次检查"');
    has(hPart, "需池主重新授权 Colab");
    ok(!hPart.includes("自动抢卡已暂停"), "混合态不得误标全池暂停");
    const CPartMem = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...partialPool, is_owner: false, role: "member", readonly: true}], colab_invitation_count: 0}, {hash: "#/colab/shared/colab%3Aalice", filename: "overview.js", me: memMe});
    has(run(CPartMem, `colabGrabProgressSec(D.colab_pools[0], ${now})`), "1 条待池主处理");
    const allTripped = {
      ...partialPool,
      grab_attention: {...partialPool.grab_attention, waiting_count: 0, account_blocked: true, title: "自动抢卡已暂停"},
      grab_progress: {...partialPool.grab_progress, next_check_at: null, tier_cool: {"T4:std": now + 90}, tasks: [partialPool.grab_progress.tasks[0]]},
    };
    const CAll = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [allTripped], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: ownerMe});
    const hAll = run(CAll, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(hAll, "自动抢卡已暂停");
    ok(!hAll.includes("data-cgrab-cd") && !hAll.includes("下次试抢"), "全池硬停摆时不应显示误导性试抢倒计时");
    const CPartEn = mkCtx(ovSrc, {generated: now, hosts: [], projects: [], colab_pools: [{...partialPool, label: "Alice Pool", grab_attention: {...partialPool.grab_attention, msg: "Re-authorize Colab"}}], colab_invitation_count: 0}, {hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: {...ownerMe, lang: "en", resolved_lang: "en"}});
    const hPartEn = run(CPartEn, `colabGrabProgressSec(D.colab_pools[0], ${now})`);
    has(hPartEn, "Some auto-grab tasks paused");
    has(hPartEn, "Next check for others");
    ok(adoptSent === 0, "缺 endpoint 时不应发起收编请求");
    {
      // #2123：共享多槽卡停止优先匹配槽位，单槽卡保留 stop_release
      const killPayloads = [];
      const multiPool = {
        ...basePool, is_owner: true, role: "owner", readonly: false, actions: ownerActions(),
        manual_online: [], manual_sessions: [], waiting: [], waiting_total: 0,
        warm_cards: [
          {
            session_name: "wc-shared", host_id: "h-shared", state: "busy",
            attempt_id: "a1", project: "proj-a", jobs_name: "j.txt", job_name: "job1",
            actions: {release: blocked("有邻槽运行中")},
            slots: [
              {attempt_id: "a1", project: "proj-a", jobs_name: "j.txt", job_name: "job1", actions: {stop: {allowed: true, visible: true, confirm: true, reason: null}}},
              {attempt_id: "a2", project: "proj-a", jobs_name: "j.txt", job_name: "job2", actions: {stop: {allowed: true, visible: true, confirm: true, reason: null}}},
            ],
          },
          {
            session_name: "wc-single", host_id: "h-single", state: "busy",
            attempt_id: "a3", project: "proj-a", jobs_name: "j.txt", job_name: "job3",
            actions: {
              stop: {allowed: true, visible: true, confirm: true, reason: null},
              stop_release: {allowed: true, visible: true, confirm: true, reason: null},
            },
            slots: [
              {attempt_id: "a3", project: "proj-a", jobs_name: "j.txt", job_name: "job3", actions: {stop: {allowed: true, visible: true, confirm: true, reason: null}}},
            ],
          },
        ],
      };
      const slotSnap = {generated: now, hosts: [], projects: [], colab_pools: [multiPool], colab_invitation_count: 0};
      const CSlot = mkCtx(ovSrc, slotSnap, {
        hash: "#/colab/mine/colab%3Aalice", filename: "overview.js", me: {...ownerMe, own: ["proj-a"]},
        fetch: async (u, opt) => {
          if (String(u) === "api/queue/kill") {
            killPayloads.push(JSON.parse(opt?.body || "{}"));
            return {ok: true, status: 200, json: async () => ({ok: true})};
          }
          return {ok: true, status: 200, json: async () => structuredClone(slotSnap)};
        },
      });
      const d1 = {cpid: "colab:alice", proj: "proj-a", jobs: "j.txt", job: "job1", aid: "a1", managed: "1"};
      await run(CSlot, `colabPoolAct("kill-keep", ${JSON.stringify(d1)})`);
      ok(killPayloads.length === 0, "多槽卡首个槽位首击不应发请求");
      await run(CSlot, `colabPoolAct("kill-keep", ${JSON.stringify({...d1, cpYes: "1"})})`);
      ok(killPayloads.length === 1 && killPayloads[0].job === "job1" && killPayloads[0].release === false, "多槽卡首个槽位确认停止后应发出保卡停止请求");
      const d3 = {cpid: "colab:alice", proj: "proj-a", jobs: "j.txt", job: "job3", aid: "a3", managed: "1"};
      await run(CSlot, `colabPoolAct("release", ${JSON.stringify(d3)})`);
      ok(killPayloads.length === 1, "单槽卡 stop_release 首击不应发请求");
      await run(CSlot, `colabPoolAct("release", ${JSON.stringify({...d3, cpYes: "1"})})`);
      ok(killPayloads.length === 2 && killPayloads[1].job === "job3" && killPayloads[1].release === true, "单槽卡 stop_release 仍应命中整卡并发出释放请求");
      await run(CSlot, `colabPoolAct("release", ${JSON.stringify(d1)})`);
      await run(CSlot, `colabPoolAct("release", ${JSON.stringify({...d1, cpYes: "1"})})`);
      ok(killPayloads.length === 2, "多槽卡无 stop_release 时应拦截整卡释放");
    }
  });
  ta("overview", "#2227 PR-3：Drive 体检失败与公共目录等待态不误报升级，仅真实旧协议提示升级", async () => {
    const ownerMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: [], hosts: [], scopes: ["read", "project"]};
    const cases = [
      ["overview_colab_drive_probe.json", "Drive 网络波动", "公共：网络波动", "网络连接异常，稍后自动重试"],
      ["overview_colab_drive_probe_expired.json", "Drive 需重登", "公共：授权过期", "Google Drive 授权已过期"],
    ];
    for (const [file, topBadge, pubBadge, reason] of cases) {
      const snap = JSON.parse(JSON.stringify(J(file)));
      const pid = "colab:boss";
      const C = mkCtx(ovSrc, snap, {
        hash: "#/colab", filename: "overview.js", me: ownerMe,
        fetch: async u => {
          if (String(u).includes("/members")) return {ok: true, status: 200, json: async () => structuredClone(snap._colab_members[pid])};
          if (String(u).includes("/host")) return {ok: true, status: 200, json: async () => structuredClone(snap._colab_host[pid])};
          return {ok: true, status: 200, json: async () => structuredClone(snap)};
        },
      });
      const hCard = page(C, "#/colab");
      has(hCard, topBadge, file + " 主卡应准确展示 Drive 异常");
      ok(!hCard.includes("待升级供给端") && !hCard.includes("upgrade_required"), file + " 主卡不应误报升级");
      page(C, "#/colab/edit/colab%3Aboss/members");
      await new Promise(r => setTimeout(r, 20));
      const hMem = el(C, "drwp").innerHTML;
      has(hMem, pubBadge, file + " 公共目录应准确展示等待原因");
      has(hMem, reason, file + " 悬停提示应携带真实脱敏原因");
      ok(!hMem.includes("待升级供给端") && !hMem.includes("等池主配置"), file + " 公共目录不应误报升级或未配置");
    }
    const C = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_colab_drive_probe.json"))), {hash: "#/colab", filename: "overview.js", me: ownerMe});
    for (const [code, badge, level] of [
      ["network", "网络波动", "warn"],
      ["rate_limit", "网络波动", "warn"],
      ["token_expired", "授权过期", "warn"],
      ["login_required", "待登录", "warn"],
      ["pending", "体检中", "mute"],
      ["enable_pending", "体检中", "mute"],
      ["binding_conflict", "暂不可用", "warn"],
      ["upgrade_required", "待升级供给端", "warn"],
      ["setup_required", "等池主配置", "mute"],
    ]) {
      const m = run(C, `colabDriveShareMeta({state: "waiting_setup", error_code: "${code}"})`);
      ok(m.badge === badge && m.level === level, `waiting_setup(${code}) 期望 ${badge}/${level}，实际 ${JSON.stringify(m)}`);
    }
    const tokMeta = run(C, 'colabDriveSetupMeta({drive_share_protocol: 1, drive_public_protocol: 1, sync_protocol: 1, drive_share_ready: false, drive_setup_code: "token_expired"})');
    ok(tokMeta.badge === "Drive 需重登" && !tokMeta.upgradeRequired && tokMeta.syncProtocol === 1 && !tokMeta.autoSyncReady, "token_expired 应显示需重登且保留协议 1");
    const oldMeta = run(C, 'colabDriveSetupMeta({drive_share_protocol: 0, drive_public_protocol: 0, sync_protocol: 0, provider_online: true})');
    ok(oldMeta.upgradeRequired && oldMeta.badge === "待升级供给端", "真实旧协议仍须提示升级供给端");
    const CEn = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_colab_drive_probe_expired.json"))), {hash: "#/colab", filename: "overview.js", me: {...ownerMe, lang: "en", resolved_lang: "en"}});
    has(page(CEn, "#/colab"), "Drive expired");
    ok(run(CEn, 'colabDriveShareMeta({state: "waiting_setup", error_code: "network"}).badge') === "Network issue", "network 英文公共目录徽标");
    ok(run(CEn, 'colabDriveShareMeta({state: "waiting_setup", error_code: "token_expired"}).badge') === "Auth expired", "token_expired 英文公共目录徽标");
    const memPool = {pool_id: "colab:boss", is_owner: false, owner: "boss", drive_share_protocol: 1, drive_public_protocol: 1, sync_protocol: 1, drive_setup_code: "network", drive_public_code: "network", my_drive: {state: "waiting_setup", error_code: "network"}};
    const hRow = run(C, `colabDriveResRow(${JSON.stringify(memPool)})`);
    ok(!hRow.includes("待升级供给端"), "成员存储行不应误报升级");
  });
  ta("overview", "#2238 PR-4：冷启动预约隔离待核对、撤单核验中、已启动待确认停单与 cancel_reservation 交互", async () => {
    const ownerMe = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, ops: true, entry: "lan", entry_name: "内网", own: ["proj-a"], hosts: [], scopes: ["read", "project"]};
    const snap = JSON.parse(JSON.stringify(J("overview_colab_supply.json")));
    const calls = [];
    let nextRes = {ok: true, backend: "colab_pool", host: "colab:cancel", project: "proj-a", root: "/colab:cancel/proj-a", jobs: "colab.txt", job_id: 8201, remaining: 2, removed: [], cascaded: [], dry_run: false, result: "cancel_pending", reason_code: "cancel_pending", reason: "已停止后续启动，正在核验原任务是否运行", out: "[labmon] 已停止后续启动，正在核验原任务是否运行\n"};
    const C = mkCtx(ovSrc, snap, {
      hash: "#/colab/mine/colab%3Acancel", filename: "overview.js", me: ownerMe,
      fetch: async (u, o) => {
        if (String(u) === "api/queue/rm") {
          calls.push(JSON.parse(o?.body || "{}"));
          return {ok: true, status: 200, json: async () => structuredClone(nextRes)};
        }
        return {ok: true, status: 200, json: async () => structuredClone(snap)};
      },
    });
    const html = page(C, "#/colab/mine/colab%3Acancel");
    clean(html, "#2238 overview_colab_supply #/colab/mine/colab:cancel");
    has(html, "冷启动待核对", "隔离预约等待行应显示冷启动待核对");
    has(html, "撤单核验中", "撤单核验行与热卡应显示撤单核验中");
    has(html, "待确认停单", "已启动热卡应显示待确认停单");
    has(html, "取消预约并移除", "可撤单预约应显示取消预约并移除按钮");
    ok(!html.includes("即将上卡"), "冷启动隔离与撤单核验不得再误显示即将上卡");
    has(html, 'data-cp-act="q-cancel-res" data-cp-src="wait" data-cpid="colab:cancel" data-proj="proj-a" data-jobs="colab.txt" data-job="hold_demo" data-jid="8201"');
    has(html, 'data-cp-act="q-cancel-res" data-cp-src="card" data-cpid="colab:cancel" data-proj="proj-a" data-jobs="colab.txt" data-job="hold_demo" data-jid="8201"');
    ok(!html.includes('data-job="cancel_demo" data-jid="8202"'), "撤单核验中不得渲染可点击撤单按钮");
    const dHold = {cpid: "colab:cancel", proj: "proj-a", jobs: "colab.txt", job: "hold_demo", jid: "8201", cpSrc: "wait"};
    await run(C, `colabPoolAct("q-cancel-res", ${JSON.stringify(dHold)})`);
    ok(calls.length === 0, "撤单首击不得直接发请求");
    const openWait = el(C, "view").innerHTML;
    ok((openWait.match(/data-cp-yes="1"/g) || []).length === 1, "点击队列行撤单只应打开 1 个确认弹窗");
    has(openWait, 'data-cp-src="wait" data-cpid="colab:cancel" data-proj="proj-a" data-jobs="colab.txt" data-job="hold_demo" data-jid="8201" data-cp-yes="1"');
    await run(C, `colabPoolAct("q-cancel-res", ${JSON.stringify({...dHold, cpSrc: "card"})})`);
    const openCard = el(C, "view").innerHTML;
    ok((openCard.match(/data-cp-yes="1"/g) || []).length === 1, "点击实例卡撤单只应打开 1 个确认弹窗");
    has(openCard, 'data-cp-src="card" data-cpid="colab:cancel" data-proj="proj-a" data-jobs="colab.txt" data-job="hold_demo" data-jid="8201" data-cp-yes="1"');
    await run(C, `colabPoolAct("q-cancel-res", ${JSON.stringify({...dHold, cpSrc: "card", cpYes: "1"})})`);
    ok(calls.length === 1 && calls[0].cancel_reservation === true && calls[0].job_id === 8201 && calls[0].names[0] === "hold_demo", "撤单确认后须带原 job_id 与 cancel_reservation:true");
    has(el(C, "view").innerHTML, "已停止后续启动，正在核验原任务是否运行");
    const CEn = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_colab_supply.json"))), {hash: "#/colab/mine/colab%3Acancel", filename: "overview.js", me: {...ownerMe, lang: "en", resolved_lang: "en"}});
    const htmlEn = page(CEn, "#/colab/mine/colab%3Acancel");
    has(htmlEn, "Startup hold");
    has(htmlEn, "Cancel reservation");
    has(htmlEn, "Cancelling");
    has(htmlEn, "Confirm stop");
    ok(!htmlEn.includes("Starting soon"), "英文版隔离与撤单核验不得误显示 Starting soon");
    // 旧身份失效后不得沿用确认框提交
    snap.colab_pools.find(p => p.pool_id === "colab:cancel").waiting[0].job_id = 9999;
    run(C, 'D.colab_pools.find(p => p.pool_id === "colab:cancel").waiting[0].job_id = 9999; D.colab_pools.find(p => p.pool_id === "colab:cancel").warm_cards[0].job_id = 9999;');
    await run(C, `colabPoolAct("q-cancel-res", ${JSON.stringify({...dHold, cpYes: "1"})})`);
    ok(calls.length === 1, "同名重建更换 job_id 后旧确认不得提交");
  });
};
