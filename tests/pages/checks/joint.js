// #1819 PR-4：同共享盘多算力池联合认领前端交互、去重口径、零泄密与纯池用户回归测试
"use strict";

const fs = require("fs");
const path = require("path");
const {mkCtx} = require("../dom.js");

module.exports = function register(ctx) {
  const {t, ta, ok, has, run, el, ovSrc, accCtx, pjCtx, page, app, ADMIN_ME, USER_ME, J, clean} = ctx;
  const OV = J("overview_joint.json");
  const PJ = J("project_joint.json");
  const ROOT = path.resolve(__dirname, "..", "..", "..");
  const FORBIDDEN = ["joint-v1", "generation", "wait_pool", "authority"];

  const assertNoInternalTerms = (html, where) => {
    for (const bad of FORBIDDEN) {
      ok(!html.includes(bad), `${where} 不得泄露内部协议词 ${bad}`);
    }
  };

  t("joint", "总览去重计数（3+2+4=9）与切换条不重复累加联合待领", () => {
    const C = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const wm = run(C, "homeWaitingData(D.hosts)");
    ok(wm.waitTotal === 9, `waitTotal 应去重为 9，实际 ${wm.waitTotal}`);
    ok(wm.items.length === 9, `合并后可见等待项应去重为 9，实际 ${wm.items.length}`);
    const kd = run(C, "homeKpiData()");
    ok(kd.poolQueued === 9, `KPI poolQueued 应去重为 9，实际 ${kd.poolQueued}`);
    const homeHtml = page(C, "#/");
    has(homeHtml, "9", "总览应展示去重排队数 9");
    assertNoInternalTerms(homeHtml, "总览页");

    const poolHtml = page(C, "#/pool/public/pool-east");
    has(poolHtml, "9", "算力池切换条应展示去重排队数 9");
    ok(!/排队 11|排队 13/.test(poolHtml), "算力池切换条不得累加重复联合任务");
    clean(poolHtml, "联合算力池页");
  });

  t("joint", "算力池页分列本池排队与联合待领、4 种状态标签及 .seg 筛选兼容分页", () => {
    const C = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const east = page(C, "#/pool/public/pool-east");
    has(east, "本池排队 3");
    has(east, "联合待领 2");
    has(east, "联合 · 预计本池");
    has(east, "联合 · 其他池也可承接");
    has(east, 'data-pqf="all"');
    has(east, 'data-pqf="local"');
    has(east, 'data-pqf="joint"');
    ok(!east.includes("<select"), "排队分段筛选不得使用原生 <select>");
    ok(!east.includes("联合待领 3"), "joint_waiting 不得与 joint_eligible 相加");
    assertNoInternalTerms(east, "东区 A 池");

    run(C, 'poolQueueFilterSet("pool-east", "joint")');
    const eastJoint = el(C, "view").innerHTML;
    has(eastJoint, "本池排队 3", "筛选不应改变表头本池排队总计");
    has(eastJoint, "联合待领 2", "筛选不应改变表头联合待领总计");
    has(eastJoint, "j-exp");
    ok(!eastJoint.includes("w-nm\">e1<"), "联合筛选应隐藏本池专属行");

    run(C, 'poolQueueFilterSet("pool-east", "local")');
    const eastLocal = el(C, "view").innerHTML;
    has(eastLocal, "e1");
    ok(!eastLocal.includes("j-exp"), "本池筛选应隐藏联合行");

    const west = page(C, "#/pool/public/pool-west");
    has(west, "本池排队 4");
    has(west, "联合待领 2");
    has(west, "联合 · 可承接");
    has(west, "联合 · 本池规格不足");
    has(west, "由其他池承接");
    assertNoInternalTerms(west, "西区 B 池");

    // 截断分页场景：当前页无联合行时给出加载更多提示
    const trunc = JSON.parse(JSON.stringify(OV));
    const pe = trunc.pool.pools[0];
    pe.queue.items = pe.queue.items.slice(0, 3);
    pe.queue.items_total = 125;
    pe.queue.items_truncated = true;
    const CT = accCtx(trunc, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(CT, 'poolQueueFilterSet("pool-east", "joint")');
    const tHtml = page(CT, "#/pool/public/pool-east");
    has(tHtml, "继续加载更多");
    has(tHtml, "已载入 3/125");

    // 无联合任务的池不显示多余 .seg 筛选控件
    const plain = JSON.parse(JSON.stringify(OV));
    plain.pool.pools[0].queue.joint_eligible = 0;
    plain.pool.pools[0].queue.joint_waiting = 0;
    plain.pool.pools[0].queue.items = plain.pool.pools[0].queue.items.slice(0, 3);
    plain.pool.pools[0].queue.items_total = 3;
    const CP = accCtx(plain, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const pHtml = page(CP, "#/pool/public/pool-east");
    ok(!pHtml.includes("data-pqf="), "无联合任务时不应渲染多余 .seg 筛选控件");
  });

  t("joint", "普通成员匿名联合行零越权泄露", () => {
    const anonSnap = JSON.parse(JSON.stringify(OV));
    anonSnap.pool.unique_queued = 2;
    anonSnap.sched = {unique_queued: 1, cap_min: 30, hl_h: 24, use_sum: 0.5, contended: false, crank_n: 1, projects: []};
    anonSnap.pool.pools = [anonSnap.pool.pools[0]];
    const p0 = anonSnap.pool.pools[0];
    p0.queue = {
      lists: 1, claims: {}, backlog: 2, queued_total: 1, joint_eligible: 1, joint_waiting: 1, items_total: 2,
      items: [
        {name: "my-job", project: "proj-my", pool_rank: 1, state: "wait", gpu_n: 1, since: OV.generated - 60},
        {other: true, joint: true, joint_status: "shared", pool_rank: 2, state: "wait", gpu_n: 1, since: OV.generated - 60},
      ],
    };
    const USR = accCtx(anonSnap, {...USER_ME, name: "carol", admin: false, account: true, write: true, hosts: [], pools: ["pool:pool-east"], own: ["proj-my"]});
    const html = page(USR, "#/pool/public/pool-east");
    has(html, 'data-joint="anon"');
    has(html, "自动分配");
    ok(!html.includes("西区 B 池"), "匿名联合行不得泄露无权池名称");
    ok(!html.includes("proj-a"), "匿名联合行不得泄露他人项目");
    ok(!html.includes("/shared/proj-a"), "匿名联合行不得泄露他人目录路径");
    ok(!html.includes("其他池也可承接"), "匿名联合行不得暗示其他池存在");
    assertNoInternalTerms(html, "普通成员联合池");
  });

  t("joint", "项目页单车道联合展示、实际 exec_pool 与阻塞原因且不猜落点", () => {
    const PG = pjCtx(PJ, ctx.EVN);
    // 折叠态顶层 runningCard 仍需立刻展示撤权提示与实际执行池
    const collapsedHtml = app(PG);
    has(collapsedHtml, "西区 B 池权限已收回，当前仅由东区 A 池承接");
    has(collapsedHtml, "当前跑在 西区 B 池（srv-west-1）");
    // 展开任务明细检查单车道与逐行阻塞/无落点口径
    run(PG, 'SS.set("jobsOpen", true); render();');
    const html = app(PG);
    const laneMatches = html.match(/data-lane="lane-j"/g) || [];
    ok(laneMatches.length === 1, `联合清单必须保持单一车道，实际 ${laneMatches.length}`);
    has(html, "联合 东区 A 池、西区 B 池");
    has(html, "西区 B 池权限已收回，当前仅由东区 A 池承接");
    has(html, "当前跑在 西区 B 池（srv-west-1）");
    has(html, "当前未采集到目标池规格信息，稍后自动重试");
    ok(!html.includes("永久放不下"), "无明确规格证据时不得宣称永久放不下");
    // 未开跑任务 j_no_exec 不得猜成东区 A 池
    const rowNoExec = html.match(/<tr id="job-j_no_exec"[\s\S]*?<\/tr>/)?.[0] || "";
    ok(rowNoExec && !rowNoExec.includes("data-exec-loc="), "无 exec_pool/host 的排队任务不得误用预测或首个候选池填充");
    assertNoInternalTerms(html, "联合项目页");

    // 空 joint_hint 不得渲染提示条
    const pjClean = JSON.parse(JSON.stringify(PJ));
    pjClean.lanes[0].joint_hint = "";
    pjClean.lanes[0].joint_state = "active";
    const PGC = pjCtx(pjClean, ctx.EVN);
    run(PGC, 'SS.set("jobsOpen", true); render();');
    ok(!app(PGC).includes("joint-hint"), "空 joint_hint 不得渲染提示条");
  });

  ta("joint", "统一 pool_auto 选池（自动/按共享盘/多池）、跨盘隔离与纯池提交校验", async () => {
    const calls = [];
    let qnResp = {ok: true, host: "domain", entry: "domain", joint: "jreg-new", pools: ["pool-east", "pool-west"],
      joint_state: "active", joint_hint: "", out: "已自动选择同盘算力池，后续使用 domain 管理清单。"};
    const pureSnap = JSON.parse(JSON.stringify(OV));
    pureSnap.hosts = [];
    const USR = mkCtx(ovSrc, pureSnap, {
      hash: "#/p/proj-a/manage",
      filename: "overview.js",
      me: {...USER_ME, name: "amy", admin: false, account: true, write: true, hosts: [],
           pools: ["pool:pool-east", "pool:pool-west", "pool:pool-gpu2", "pool:pool-gpu3"],
           own: ["proj-a", "proj-b", "proj-s", "proj-u"]},
      fetch: async (url, opt) => {
        const body = opt?.body ? JSON.parse(opt.body) : null;
        calls.push({url, body});
        if (url === "api/worker/add") return {ok: true, status: 200, json: async () => ({rc: 1, err: "模拟失败"})};
        if (url.includes("overview.json")) return {ok: true, status: 200, json: async () => pureSnap};
        return {ok: true, status: 200, json: async () => qnResp};
      },
    });
    const mHtml = page(USR, "#/p/proj-a/manage");
    has(mHtml, "新建或登记清单");
    has(mHtml, "自动分配");
    ok(!mHtml.includes("选择共享盘"), "单盘项目不应展示选择共享盘");
    ok(!mHtml.includes("指定单池"), "取消单池锁定后不应再展示指定单池");
    has(mHtml, "指定多池");
    has(mHtml, "联合 东区 A 池、西区 B 池");
    has(mHtml, "西区 B 池权限已收回，当前仅由东区 A 池承接");
    ok(!mHtml.includes('data-reg="mv"'), "联合登记不应显示单机换迁按钮");
    ok(!mHtml.includes("<select"), "新建清单表单不得使用原生 <select>");
    ok(!mHtml.includes("NaN") && !mHtml.includes("undefined"), "proj-a 管理页不得出现 NaN/undefined");

    // joint 默认选中「自动分配」，提交裸 host:"pool"（不传 pools、不传 auto_expand）
    run(USR, 'QN["proj-a"].jobs = "batch2.txt"; QN["proj-a"].par = "2";');
    await run(USR, 'qnAct("submit", "proj-a")');
    const subCalls = () => calls.filter(c => c.url === "api/queue/new" || c.url === "api/worker/add");
    ok(subCalls().length === 1 && subCalls()[0].url === "api/queue/new", `应提交至 api/queue/new，实际 ${JSON.stringify(calls.map(c => c.url))}`);
    ok(subCalls()[0].body.host === "pool" && !("pools" in subCalls()[0].body) && !("auto_expand" in subCalls()[0].body),
      `joint 自动模式应发裸 host:"pool" 且不带 pools/auto_expand，实际 ${JSON.stringify(subCalls()[0].body)}`);
    const rcptA = el(USR, "drwp").innerHTML;
    has(rcptA, "东区 A 池、西区 B 池", "联合回执应展示可读池名");
    has(rcptA, "domain", "联合回执应提示后续使用 domain 管理");
    has(rcptA, "已自动选择同盘算力池", "联合回执应展示后端 out 提示");

    // 显式「指定多池」少于 2 池拦截
    run(USR, 'qnAct("mode:joint", "proj-a")');
    run(USR, 'QN["proj-a"].sel = new Set(["pool-east"]);');
    const badPl = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!!badPl.err, "指定多池仅选 1 个池必须被拦截");

    // 新建模式残留非法 par 时，切到登记已有清单不得被隐藏的 par 阻断
    run(USR, 'QN["proj-a"].par = "0"; QN["proj-a"].sel = new Set(["pool-east", "pool-west"]); QN["proj-a"].jobs = "old.txt";');
    const badParNew = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!!badParNew.err, "新建模式 par=0 必须被拦截");
    run(USR, 'qnAct("act:add", "proj-a"); QN["proj-a"].root = "/shared/proj-a"; QN["proj-a"].jobs = "old.txt"; QN["proj-a"].sel = new Set(["pool-east", "pool-west"]);');
    const addWithBadPar = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!addWithBadPar.err && addWithBadPar.url === "api/worker/add" && addWithBadPar.body.pools === "pool-east,pool-west",
      `登记已有清单时隐藏的非法 par 不得阻断提交，实际 ${JSON.stringify(addWithBadPar)}`);

    // 切回自动分配 + 登记已有清单应发裸 host:"pool"
    run(USR, 'qnAct("mode:auto", "proj-a"); QN["proj-a"].root = "/shared/proj-a"; QN["proj-a"].jobs = "old-auto.txt";');
    const addAuto = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!addAuto.err && addAuto.url === "api/worker/add" && addAuto.body.host === "pool" && !("pools" in addAuto.body),
      `登记已有清单自动模式应发裸 host:"pool"，实际 ${JSON.stringify(addAuto)}`);

    // 显式指定多池登记已有文件检查 rc != 0
    run(USR, 'qnAct("mode:joint", "proj-a"); QN["proj-a"].root = "/shared/proj-a"; QN["proj-a"].jobs = "old.txt"; QN["proj-a"].sel = new Set(["pool-east", "pool-west"]);');
    await run(USR, 'qnAct("submit", "proj-a")');
    ok(subCalls()[1]?.url === "api/worker/add" && subCalls()[1]?.body.pools === "pool-east,pool-west", "worker/add 应传逗号拼接 pools");
    has(el(USR, "drwp").innerHTML, "模拟失败", "worker/add rc 非 0 必须展示错误");

    // queue/new HTTP 200 但 ok:false 时必须报错且展示 out
    qnResp = {ok: false, out: "模拟业务拒绝"};
    run(USR, 'qnAct("act:new", "proj-a"); qnAct("mode:auto", "proj-a"); QN["proj-a"].jobs = "bad.txt"; QN["proj-a"].par = "1";');
    await run(USR, 'qnAct("submit", "proj-a")');
    has(el(USR, "drwp").innerHTML, "模拟业务拒绝", "queue/new ok:false 必须展示错误");

    // choose 多盘隔离：绝不预选第一块盘；按 pool_groups 每块共享盘只提供一个选项，提交组内任一 pool:<id>
    const bHtml = page(USR, "#/p/proj-b/manage");
    has(bHtml, "选择共享盘");
    has(bHtml, "指定多池");
    ok(!bHtml.includes("指定单池"), "跨盘项目不应展示指定单池");
    ok(!bHtml.includes("NaN") && !bHtml.includes("undefined"), "proj-b 管理页不得出现 NaN/undefined");
    ok(!bHtml.includes("<select"), "proj-b 表单不得使用原生 <select>");
    run(USR, 'QN["proj-b"].jobs = "multi.txt";');
    ok(!!run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-b"))').err, "choose 默认不得静默预选第一块盘");
    run(USR, 'qnAct("mode:drive", "proj-b");');
    const drvHtml = el(USR, "drwp").innerHTML;
    ok((drvHtml.match(/data-qn-drive/g) || []).length === 2, "跨 2 块共享盘应仅提供 2 个共享盘选项而非逐池单选");
    has(drvHtml, "东区 A 池、西区 B 池");
    ok(!!run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-b"))').err, "未选共享盘前不得提交");
    run(USR, 'qnAct("drive:pool-east,pool-west", "proj-b");');
    const drvSel = run(USR, 'qnSelectedPools(QN["proj-b"], projPoolMeta(D.projects.find(x => x.id === "proj-b")), projJointGroups(D.projects.find(x => x.id === "proj-b")))');
    ok(drvSel.join(",") === "pool-east,pool-west", `选共享盘应按整组核对能力，实际 ${JSON.stringify(drvSel)}`);
    const drvPl = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-b"))');
    ok(!drvPl.err && drvPl.body.host === "pool:pool-east" && !("pools" in drvPl.body),
      `选共享盘应提交组内代表 pool:<id> 触发同盘自动联合，实际 ${JSON.stringify(drvPl)}`);
    has(el(USR, "drwp").innerHTML, "自动覆盖同盘有权池");

    // 显式指定多池隔离跨盘混选
    run(USR, 'qnAct("mode:joint", "proj-b");');
    ok(run(USR, 'QN["proj-b"].groupPools.length') === 0, "choose 切到指定多池时仍不得静默预选第一组");
    run(USR, 'qnAct("grp:pool-gpu2,pool-gpu3", "proj-b");');
    const multiPl = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-b"))');
    ok(Array.isArray(multiPl.body.pools) && multiPl.body.pools.join(",") === "pool-gpu2,pool-gpu3", `多组应仅提交当前组显式数组，实际 ${JSON.stringify(multiPl.body?.pools)}`);
    run(USR, 'QN["proj-b"].sel.add("pool-east");');
    const isoPl = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-b"))');
    ok(!isoPl.body.pools.includes("pool-east"), "多组模式下严禁跨共享盘混选");

    // 单机并发能力（per_host）按整组共享盘核对：同盘兄弟池主机缺 per_host1 时必须告警
    const capSnap = JSON.parse(JSON.stringify(OV));
    capSnap.hosts = [
      {id: "srv-east-1", label: "东区 1", pool_id: "pool-east", worker_up: true, status: {caps: ["per_host1"]}},
      {id: "srv-west-1", label: "西区 1", pool_id: "pool-west", worker_up: true, status: {caps: []}},
    ];
    const CAP = mkCtx(ovSrc, capSnap, {
      hash: "#/p/proj-b/manage",
      filename: "overview.js",
      me: {...USER_ME, name: "amy", admin: false, account: true, write: true, hosts: [],
           pools: ["pool:pool-east", "pool:pool-west", "pool:pool-gpu2", "pool:pool-gpu3"], own: ["proj-b"]},
    });
    page(CAP, "#/p/proj-b/manage");
    run(CAP, 'qnAct("mode:drive", "proj-b"); qnAct("drive:pool-east,pool-west", "proj-b");');
    has(el(CAP, "drwp").innerHTML, 'data-per-host-warn="1"', "同盘兄弟池缺 per_host1 时选共享盘必须显示升级提示");
  });

  ta("joint", "pool_auto single/upgrade/choose-单组/none/旧快照缺字段与自动扩池回执", async () => {
    const snap = JSON.parse(JSON.stringify(OV));
    snap.hosts = [];
    snap.projects.push(
      {...snap.projects[0], id: "proj-cs", title: "跨盘单联合组", owner: "amy", lanes: [],
       compute: {pools: ["pool-east", "pool-west", "pool-gpu2"], pool_groups: [["pool-east", "pool-west"], ["pool-gpu2"]],
                 joint_groups: [["pool-east", "pool-west"]], pool_auto: "choose"}},
      {...snap.projects[0], id: "proj-named", title: "默认命名池", owner: "amy", lanes: [],
       compute: {pools: ["pool"], pool_groups: [["pool"]], joint_groups: [], pool_auto: "single"}},
      {...snap.projects[0], id: "proj-named2", title: "跨盘默认命名池", owner: "amy", lanes: [],
       compute: {pools: ["pool", "pool-west"], pool_groups: [["pool"], ["pool-west"]], joint_groups: [], pool_auto: "choose"}},
      {...snap.projects[0], id: "proj-usub", title: "升级中可挑就绪子集", owner: "amy", lanes: [],
       compute: {pools: ["pool-east", "pool-west", "pool-old"], pool_groups: [["pool-east", "pool-west", "pool-old"]],
                 joint_groups: [["pool-east", "pool-west"]], pool_auto: "upgrade"}},
      {...snap.projects[0], id: "proj-none", title: "无池项目", owner: "amy", lanes: [],
       compute: {pools: [], pool_groups: [], joint_groups: [], pool_auto: "none"}},
      {...snap.projects[0], id: "proj-stale", title: "旧快照项目", owner: "amy", lanes: [],
       compute: {pools: ["pool-east", "pool-west"], joint_groups: [["pool-east", "pool-west"]]}},
      {...snap.projects[0], id: "proj-many", title: "六盘项目", owner: "amy", lanes: [],
       compute: {pools: ["p1", "p2", "p3", "p4", "p5", "p6"],
                 pool_groups: [["p1"], ["p2"], ["p3"], ["p4"], ["p5"], ["p6"]],
                 joint_groups: [], pool_auto: "choose"}},
    );
    let lastBody = null;
    let nextResp = null;
    const USR = mkCtx(ovSrc, snap, {
      hash: "#/p/proj-s/manage",
      filename: "overview.js",
      me: {...USER_ME, name: "amy", admin: false, account: true, write: true, hosts: [],
           pools: ["pool:pool-east", "pool:pool-west", "pool:pool-gpu2", "pool:pool", "pool:pool-old",
                   "pool:p1", "pool:p2", "pool:p3", "pool:p4", "pool:p5", "pool:p6"],
           own: ["proj-s", "proj-u", "proj-usub", "proj-cs", "proj-named", "proj-named2", "proj-none", "proj-stale", "proj-many"]},
      fetch: async (url, opt) => {
        if (url === "api/queue/new") {
          lastBody = JSON.parse(opt.body);
          const resp = nextResp || {
            ok: true, host: lastBody.host,
            entry: lastBody.host === "pool" ? "pool:pool-east" : lastBody.host,
            auto_expand: true,
            out: `后续使用 ${lastBody.host === "pool" ? "pool:pool-east" : lastBody.host} 管理清单。`,
          };
          nextResp = null;
          return {ok: true, status: 200, json: async () => resp};
        }
        if (url.includes("overview.json")) return {ok: true, status: 200, json: async () => snap};
        return {ok: true, status: 200, json: async () => ({ok: true})};
      },
    });
    // single 默认自动分配发送 host:"pool"，无多余模式切换条，回执展示 auto_expand
    const sHtml = page(USR, "#/p/proj-s/manage");
    has(sHtml, "自动提交至 东区 A 池");
    ok(!sHtml.includes("选择共享盘"), "single 模式不应展示选择共享盘");
    ok(!sHtml.includes("指定单池"), "single 模式不应展示指定单池");
    ok(!sHtml.includes("指定多池"), "single 模式不应展示指定多池");
    ok(!sHtml.includes("NaN") && !sHtml.includes("undefined"), "proj-s 管理页不得出现 NaN/undefined");
    run(USR, 'QN["proj-s"].jobs = "s1.txt";');
    await run(USR, 'qnAct("submit", "proj-s")');
    ok(lastBody?.host === "pool" && !("pools" in lastBody), `single 默认应发 host:"pool"，实际 ${JSON.stringify(lastBody)}`);
    has(el(USR, "drwp").innerHTML, "同盘扩池自动覆盖", "auto_expand:true 回执应说明扩池行为");

    // 名为 pool 的默认命名池：自动分配发 host:"pool"，回执不再出现锁定单池文案
    page(USR, "#/p/proj-named/manage");
    run(USR, 'QN["proj-named"].jobs = "p1.txt";');
    nextResp = {ok: true, host: "pool", entry: "pool:pool", auto_expand: true, out: "入口 pool:pool。"};
    await run(USR, 'qnAct("submit", "proj-named")');
    ok(lastBody?.host === "pool", `单盘默认命名池自动分配应发 host:"pool"，实际 ${JSON.stringify(lastBody)}`);
    has(el(USR, "drwp").innerHTML, "同盘扩池自动覆盖", "默认命名池回执应说明自动扩池");
    ok(!el(USR, "drwp").innerHTML.includes("锁定单池"), "回执不得残留锁定单池文案");

    // 即使旧返回体意外带 auto_expand:false，回执也应仅提示管理入口，不报锁定单池
    const legacyRcpt = run(USR, 'qnBuildReceiptMsg({entry: "pool:pool", auto_expand: false}, "old.txt", "new").msg');
    has(legacyRcpt, "后续使用 pool:pool 管理。");
    ok(!legacyRcpt.includes("锁定单池"), "auto_expand:false 不得渲染已锁定单池分支");

    // 跨盘含名为 pool 的共享盘：选盘提交 host:"pool:pool"
    page(USR, "#/p/proj-named2/manage");
    run(USR, 'qnAct("mode:drive", "proj-named2"); qnAct("drive:pool", "proj-named2"); QN["proj-named2"].jobs = "p2.txt";');
    nextResp = {ok: true, host: "pool:pool", entry: "pool:pool", auto_expand: true, out: "入口 pool:pool。"};
    await run(USR, 'qnAct("submit", "proj-named2")');
    ok(lastBody?.host === "pool:pool", `跨盘选中名为 pool 的共享盘应发 host:"pool:pool"，实际 ${JSON.stringify(lastBody)}`);

    // ≥ 6 块共享盘时复用 filterMenu 而非原生 <select>
    page(USR, "#/p/proj-many/manage");
    run(USR, 'qnAct("mode:drive", "proj-many");');
    const manyHtml = el(USR, "drwp").innerHTML;
    has(manyHtml, 'data-fmenu="qn:drive:proj-many"');
    ok(!manyHtml.includes("<select"), "多共享盘筛选不得使用原生 <select>");
    run(USR, 'qnAct("drive:p3", "proj-many");');
    ok(run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-many"))').err, "未填清单名仍应拦截");
    run(USR, 'QN["proj-many"].jobs = "m6.txt";');
    ok(run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-many")).body.host') === "pool:p3", "filterMenu 选盘应提交对应代表 pool:<id>");

    // upgrade 提示升级并禁用自动分配与指定多池，不提供绕过到单池的选项
    const uHtml = page(USR, "#/p/proj-u/manage");
    has(uHtml, "未升级 worker");
    ok(!uHtml.includes("选择共享盘"), "单盘 upgrade 不应展示选择共享盘");
    ok(!uHtml.includes("指定单池"), "upgrade 不应提供锁定单池绕过");
    ok(!uHtml.includes("NaN") && !uHtml.includes("undefined"), "proj-u 管理页不得出现 NaN/undefined");
    run(USR, 'QN["proj-u"].jobs = "u1.txt";');
    ok(!!run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-u"))').err, "upgrade 默认不得自动提交");

    // upgrade 但存在 ≥2 个已升级池时，允许通过指定多池选择就绪子集
    const usHtml = page(USR, "#/p/proj-usub/manage");
    has(usHtml, "未升级 worker");
    run(USR, 'qnAct("mode:joint", "proj-usub"); QN["proj-usub"].jobs = "us1.txt";');
    const usPl = run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-usub"))');
    ok(!usPl.err && usPl.body.host === "domain" && usPl.body.pools.join(",") === "pool-east,pool-west",
      `upgrade 存在就绪子集时应允许 domain 显式多池，实际 ${JSON.stringify(usPl)}`);

    // choose 但只有一个 joint_groups 时，严禁反推默认选盘
    page(USR, "#/p/proj-cs/manage");
    run(USR, 'QN["proj-cs"].jobs = "cs.txt";');
    ok(run(USR, 'QN["proj-cs"].mode') === "", "choose（即使 joint_groups.length===1）严禁默认预选");
    ok(!!run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-cs"))').err, "choose 单联合组未选前不得提交");

    // none 隐藏表单；旧快照缺少 pool_auto 时不得反推 auto
    const nHtml = page(USR, "#/p/proj-none/manage");
    ok(!nHtml.includes('data-qn-fold="proj-none"'), "pool_auto=none 且无池时不应渲染选池表单");
    const stHtml = page(USR, "#/p/proj-stale/manage");
    has(stHtml, "请刷新算力池信息后再提交");
    run(USR, 'QN["proj-stale"].jobs = "st.txt";');
    ok(run(USR, 'QN["proj-stale"].mode') === "" && !!run(USR, 'qnPayload(D.projects.find(x => x.id === "proj-stale"))').err,
      "缺少 pool_auto 的旧快照不得反推默认选盘");
    // 刷新后 pool_auto 由 joint 变为 choose 时必须收敛退出 auto；由 choose(drive) 变为 single 时收敛回 auto
    const sw = run(USR, '(() => { const p = D.projects.find(x => x.id === "proj-s"); QN["proj-s"].mode = "auto"; p.compute = {pool_groups: [["pool-east"], ["pool-west"]], joint_groups: [], pool_auto: "choose"}; return qnEnsure(p).st.mode; })()');
    ok(sw === "", `pool_auto 变为 choose 后必须收敛退出 auto，实际 "${sw}"`);
    const sw2 = run(USR, '(() => { const p = D.projects.find(x => x.id === "proj-s"); QN["proj-s"].mode = "drive"; QN["proj-s"].drivePools = ["pool-west"]; p.compute = {pool_groups: [["pool-east"]], joint_groups: [], pool_auto: "single"}; return [qnEnsure(p).st.mode, QN["proj-s"].drivePools.length]; })()');
    ok(sw2[0] === "auto" && sw2[1] === 0, `从多盘收敛为单盘时应回到 auto 并清 drivePools，实际 ${JSON.stringify(sw2)}`);
  });

  t("joint", "共享盘与联合组用稳定标识保存选区：快照撤权/重排不漂移到其他盘或组", () => {
    const snap = JSON.parse(JSON.stringify(OV));
    snap.hosts = [];
    snap.projects.push({
      ...snap.projects[0], id: "proj-shift", title: "撤权漂移回归", owner: "amy", lanes: [],
      compute: {
        pools: ["a", "b", "c", "d"],
        pool_groups: [["a"], ["b"], ["c"]],
        joint_groups: [["a", "b"], ["c", "d"], ["e", "f"]],
        pool_auto: "choose",
      },
    });
    const C = mkCtx(ovSrc, snap, {
      hash: "#/p/proj-shift/manage",
      filename: "overview.js",
      me: {...USER_ME, name: "amy", admin: false, account: true, write: true, hosts: [],
           pools: ["pool:a", "pool:b", "pool:c", "pool:d", "pool:e", "pool:f"], own: ["proj-shift"]},
    });
    page(C, "#/p/proj-shift/manage");
    run(C, 'qnAct("mode:drive", "proj-shift"); qnAct("drive:b", "proj-shift"); QN["proj-shift"].jobs = "shift.txt";');
    ok(run(C, 'qnPayload(D.projects.find(x => x.id === "proj-shift")).body.host') === "pool:b", "初始应提交 pool:b");

    // A 被撤权导致 B 从下标 1 变为 0：必须继续提交 pool:b，不得漂移到 pool:c
    const afterDropA = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.pool_groups = [["b"], ["c"]]; const pl = qnPayload(p); return {host: pl.body?.host, err: pl.err, drivePools: QN["proj-shift"].drivePools}; })()');
    ok(!afterDropA.err && afterDropA.host === "pool:b", `A 被撤权后仍应提交 pool:b，实际 ${JSON.stringify(afterDropA)}`);

    // B 也被撤权，仅剩 [["c"]]（及仍为多盘 [["c"], ["d"]] 两种情况）：均清空选择且不得提交 pool:c
    const afterDropBMulti = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.pool_groups = [["c"], ["d"]]; const pl = qnPayload(p); return {host: pl.body?.host, err: !!pl.err, drivePools: QN["proj-shift"].drivePools}; })()');
    ok(afterDropBMulti.err && !afterDropBMulti.host && afterDropBMulti.drivePools.length === 0,
      `原盘失效且仍为多盘时应清空选中并拦截提交，实际 ${JSON.stringify(afterDropBMulti)}`);

    run(C, 'QN["proj-shift"].drivePools = ["b"];');
    const afterDropB = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.pool_groups = [["c"]]; const pl = qnPayload(p); return {host: pl.body?.host, err: !!pl.err, drivePools: QN["proj-shift"].drivePools}; })()');
    ok(afterDropB.err && !afterDropB.host && afterDropB.drivePools.length === 0,
      `仅剩 [["c"]] 时应清空选中且不得错误提交 pool:c，实际 ${JSON.stringify(afterDropB)}`);

    // 同盘拆成两块产生歧义时清空选择，绝不猜测落点
    run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.pool_groups = [["a", "b"], ["c"]]; qnAct("mode:drive", "proj-shift"); qnAct("drive:a,b", "proj-shift"); })()');
    const afterSplit = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.pool_groups = [["a"], ["b"], ["c"]]; const pl = qnPayload(p); return {host: pl.body?.host, err: !!pl.err, drivePools: QN["proj-shift"].drivePools}; })()');
    ok(afterSplit.err && !afterSplit.host && afterSplit.drivePools.length === 0,
      `原盘拆分成多块产生歧义时应清空选中，实际 ${JSON.stringify(afterSplit)}`);

    // 旧下标点击协议（如 "drive:0"）不应误选新位置上的盘
    run(C, 'qnAct("drive:0", "proj-shift");');
    ok(run(C, 'QN["proj-shift"].drivePools.length') === 0, "旧数组下标动作 drive:0 不得误选中任何共享盘");

    // 同模式：joint_groups 重排/撤权时必须按稳定成员集合定位，不得漂移到下一组
    run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.joint_groups = [["a", "b"], ["c", "d"], ["e", "f"]]; qnAct("mode:joint", "proj-shift"); qnAct("grp:c,d", "proj-shift"); })()');
    const grpShift = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.joint_groups = [["c", "d"], ["e", "f"]]; const pl = qnPayload(p); return {pools: pl.body?.pools, err: pl.err}; })()');
    ok(!grpShift.err && grpShift.pools?.join(",") === "c,d", `首组撤权后应继续提交 c,d，实际 ${JSON.stringify(grpShift)}`);
    const grpGone = run(C, '(() => { const p = D.projects.find(x => x.id === "proj-shift"); p.compute.joint_groups = [["e", "f"], ["g", "h"]]; const pl = qnPayload(p); return {pools: pl.body?.pools, err: !!pl.err, groupPools: QN["proj-shift"].groupPools, sel: [...QN["proj-shift"].sel]}; })()');
    ok(grpGone.err && !grpGone.pools && grpGone.groupPools.length === 0 && grpGone.sel.length === 0,
      `原联合组失效时应清空选中与勾选且不得漂移到 e,f，实际 ${JSON.stringify(grpGone)}`);
  });

  t("joint", "P1-6：homeWaitingData 消费 pool.my_unique_queued 精确计算个人排队与遗漏量", () => {
    const mkLong = (myUQ, {shownJoint = 120, poolMyStat = 2, schedUQ = 9, nonPoolMy = 0, totalUQ = myUQ} = {}) => {
      const s = JSON.parse(JSON.stringify(OV));
      const items = [];
      for (let i = 0; i < shownJoint; i++) {
        items.push({
          name: `j-${i}`, project: "proj-a", root: "/shared/proj-a", queue: "jobs/batch.txt",
          pool_rank: i + 1, state: "wait", gpu_n: 1, since: OV.generated - 60,
          shared: "domain", joint: "jreg-a", joint_status: "expected",
        });
      }
      s.pool.pools = [{
        ...s.pool.pools[0],
        queue: {
          lists: 1, claims: {}, backlog: totalUQ ?? shownJoint, queued_total: 0,
          joint_eligible: totalUQ ?? shownJoint, joint_waiting: poolMyStat,
          items, items_total: totalUQ ?? shownJoint, items_truncated: (totalUQ ?? shownJoint) > shownJoint,
        },
        my_stat: {...s.pool.pools[0].my_stat, queued: poolMyStat},
      }];
      if (totalUQ != null) s.pool.unique_queued = totalUQ;
      if (myUQ === undefined) delete s.pool.my_unique_queued;
      else s.pool.my_unique_queued = myUQ;
      s.sched = {...s.sched, unique_queued: schedUQ};
      if (nonPoolMy > 0) {
        const extraWaits = [];
        for (let i = 0; i < nonPoolMy; i++) {
          extraWaits.push({
            name: `np-${i}`, project: "proj-a", root: "/local/proj-a", queue: "jobs/local.txt",
            state: "wait", gpu_n: 1, since: OV.generated - 60,
          });
        }
        s.hosts = [{
          id: "solo-1", label: "独立节点 1", worker_up: true, lease_end: null, done: [], log: [],
          status: {t: OV.generated, info: {gpus: [{i: 0, name: "RTX 4090", used: 0, total: 24564, util: 0}]},
                   running: [], waiting: extraWaits, overrides: [], todo: []},
        }];
      } else {
        s.hosts = [];
      }
      return accCtx(s, {...USER_ME, name: "amy", admin: false, account: true, write: true, hosts: nonPoolMy > 0 ? ["solo-1"] : [], pools: ["pool:pool-east"], own: ["proj-a"]});
    };

    const m125 = run(mkLong(125), "homeWaitingData(D.hosts)");
    ok(m125.myWaitTotal === 125 && m125.myOmitted === 5 && !m125.myTruncUnknown, `125 条应得 total=125 omitted=5，实际 ${JSON.stringify({t: m125.myWaitTotal, o: m125.myOmitted, u: m125.myTruncUnknown})}`);
    ok(m125.waitTotal === 125, `pool.unique_queued 口径不应受影响，实际 ${m125.waitTotal}`);

    const m240 = run(mkLong(240), "homeWaitingData(D.hosts)");
    ok(m240.myWaitTotal === 240 && m240.myOmitted === 120 && !m240.myTruncUnknown, `240 条应得 total=240 omitted=120，实际 ${JSON.stringify({t: m240.myWaitTotal, o: m240.myOmitted})}`);

    // 混合 125 条联合 + 5 条池内本人普通排队（my_unique_queued=130，首屏 120）
    const mMixPool = run(mkLong(130, {shownJoint: 120, poolMyStat: 5, totalUQ: 130}), "homeWaitingData(D.hosts)");
    ok(mMixPool.myWaitTotal === 130 && mMixPool.myOmitted === 10, `池内混合 125+5 应得 total=130 omitted=10，实际 ${JSON.stringify({t: mMixPool.myWaitTotal, o: mMixPool.myOmitted})}`);

    // 混合 125 条联合（池内首屏 120）+ 5 条池外本人普通排队，池外行不得重复相加
    const mMixOut = run(mkLong(125, {shownJoint: 120, nonPoolMy: 5, totalUQ: 125}), "homeWaitingData(D.hosts)");
    ok(mMixOut.myWaitTotal === 130 && mMixOut.myOmitted === 5 && mMixOut.waitTotal === 130,
      `池内 125 + 池外 5 应得 myTotal=130 omitted=5 waitTotal=130，实际 ${JSON.stringify({mt: mMixOut.myWaitTotal, mo: mMixOut.myOmitted, wt: mMixOut.waitTotal})}`);

    // pool.my_unique_queued === 0 是有效值，不得误回退到 my_stat.queued 或 sched.unique_queued
    const mZero = run(mkLong(0, {shownJoint: 0, poolMyStat: 9, schedUQ: 9, totalUQ: 0}), "homeWaitingData(D.hosts)");
    ok(mZero.myWaitTotal === 0 && mZero.myOmitted === 0 && !mZero.myTruncUnknown,
      `my_unique_queued=0 应生效为 0，实际 ${JSON.stringify({t: mZero.myWaitTotal, o: mZero.myOmitted, u: mZero.myTruncUnknown})}`);

    // 旧快照缺失 pool.my_unique_queued 时保留原回退逻辑
    const mLegacy = run(mkLong(undefined, {shownJoint: 1, poolMyStat: 4, schedUQ: 9, totalUQ: 4}), "homeWaitingData(D.hosts)");
    ok(mLegacy.myWaitTotal === 9 && mLegacy.myOmitted === 3,
      `缺字段旧快照应保留原回退，实际 ${JSON.stringify({t: mLegacy.myWaitTotal, o: mLegacy.myOmitted})}`);

    // 多联合清单分页截断：两池首屏均只展示清单 A（120 条），清单 B（5 条规格阻塞）完全落在分页之外且主机上报等待行
    const mkMultiJoint = ({loadedB = 0, nonPoolMy = 0, plainDomain = 0, hiddenJoint = 0, asAdmin = false, plainOnPoolHost = false} = {}) => {
      const s = JSON.parse(JSON.stringify(OV));
      const basePool = s.pool.pools[0];
      const listA = Array.from({length: 120}, (_, i) => ({
        name: `a-${i}`, project: "proj-a", root: "/shared/proj-a", queue: "jobs/a.txt",
        pool_rank: i + 1, state: "wait", gpu_n: 1, since: OV.generated - 60,
        shared: "domain", joint: "jreg-a", joint_status: "expected",
      }));
      const listB = Array.from({length: loadedB}, (_, i) => ({
        name: `b-${i}`, project: "proj-a", root: "/shared/proj-a", queue: "jobs/b.txt",
        pool_rank: 121 + i, state: "nofit", gpu_n: 2, since: OV.generated - 50,
        shared: "domain", joint: "jreg-b", joint_status: "nofit",
      }));
      const mkPool = (id, label, hid) => ({
        ...basePool,
        id, host_id: `pool:${id}`, label,
        hosts: [{id: hid, label: hid, online: true, returned: false, gpus: 2, free_gpus: 0, running: 0, queued: 1}],
        queue: {
          lists: 2, claims: {}, backlog: 125, queued_total: 0,
          joint_eligible: 120, joint_waiting: 1,
          items: listA.concat(listB), items_total: 125, items_truncated: loadedB < 5,
        },
        my_stat: {...basePool.my_stat, queued: 1},
      });
      s.pool.pools = [mkPool("pool-east", "东区 A 池", "h-east-1"), mkPool("pool-west", "西区 B 池", "h-west-1")];
      s.pool.unique_queued = 125;
      s.pool.my_unique_queued = 125;
      const domQueues = [
        {project: "proj-a", root: "/shared/proj-a", jobs: "jobs/a.txt", joint: "jreg-a", pools: ["pool-east", "pool-west"], joint_state: "active"},
        {project: "proj-a", root: "/shared/proj-a", jobs: "jobs/b.txt", joint: "jreg-b", pools: ["pool-east", "pool-west"], joint_state: "active"},
      ];
      if (plainDomain > 0) {
        domQueues.push({project: "proj-a", root: "/shared/proj-a", jobs: "jobs/plain-dom.txt"});
      }
      if (hiddenJoint > 0) {
        domQueues.push({project: "proj-a", root: "/shared/proj-a", jobs: "jobs/hidden.txt", joint: "jreg-hidden", pools: [], joint_state: "blocked"});
      }
      s.regs = [{host: "domain", label: "同盘共享", state: "pool", pool_id: "domain", queues: domQueues}];
      const mkHost = (id, waiting) => ({
        id, label: id, worker_up: true, lease_end: null, done: [], log: [],
        status: {t: OV.generated, info: {gpus: [{i: 0, name: "RTX 4090", used: 0, total: 24564, util: 0}]},
                 running: [], waiting, overrides: [], todo: []},
      });
      const eastWait = [{
        name: "b-0", project: "proj-a", root: "/shared/proj-a", queue: "jobs/b.txt",
        state: "wait", gpu_n: 2, since: OV.generated - 50,
        shared: "domain", joint: "jreg-b", wait_pool: "pool-east",
      }];
      if (plainDomain > 0 && plainOnPoolHost) {
        eastWait.push({
          name: "pd-0", project: "proj-a", root: "/shared/proj-a", queue: "jobs/plain-dom.txt",
          state: "wait", gpu_n: 1, since: OV.generated - 40, shared: "domain",
        });
      }
      if (hiddenJoint > 0) {
        eastWait.push({
          name: "hj-0", project: "proj-a", root: "/shared/proj-a", queue: "jobs/hidden.txt",
          state: "wait", gpu_n: 1, since: OV.generated - 30, shared: "domain", joint: "jreg-hidden",
        });
      }
      s.hosts = [mkHost("h-east-1", eastWait), mkHost("h-west-1", [])];
      const soloWait = [];
      for (let i = 0; i < nonPoolMy; i++) {
        soloWait.push({
          name: `np-${i}`, project: "proj-a", root: "/local/proj-a", queue: "jobs/local.txt",
          state: "wait", gpu_n: 1, since: OV.generated - 60,
        });
      }
      if (plainDomain > 0 && !plainOnPoolHost) {
        for (let i = 0; i < plainDomain; i++) {
          soloWait.push({
            name: `pd-${i}`, project: "proj-a", root: "/shared/proj-a", queue: "jobs/plain-dom.txt",
            state: "wait", gpu_n: 1, since: OV.generated - 40, shared: "domain",
          });
        }
      }
      if (soloWait.length) s.hosts.push(mkHost("solo-1", soloWait));
      const viewer = asAdmin
        ? {...ADMIN_ME, name: "boss", account: true, write: true, ops: true}
        : {...USER_ME, name: "amy", admin: false, account: true, write: true,
           hosts: soloWait.length ? ["solo-1"] : [], pools: ["pool:pool-east", "pool:pool-west"], own: ["proj-a"]};
      return accCtx(s, viewer);
    };

    const mj0 = run(mkMultiJoint({loadedB: 0}), "homeWaitingData(D.hosts)");
    ok(mj0.myWaitTotal === 125 && mj0.waitTotal === 125 && mj0.myOmitted === 5,
      `首屏未展示清单 B 时总数应严格为 125（不得变 126），实际 ${JSON.stringify({mt: mj0.myWaitTotal, wt: mj0.waitTotal, mo: mj0.myOmitted})}`);

    const mj1 = run(mkMultiJoint({loadedB: 1}), "homeWaitingData(D.hosts)");
    ok(mj1.myWaitTotal === 125 && mj1.waitTotal === 125 && mj1.myOmitted === 4,
      `加载清单 B 首条后总数应保持 125，实际 ${JSON.stringify({mt: mj1.myWaitTotal, wt: mj1.waitTotal, mo: mj1.myOmitted})}`);

    const mjAdm = run(mkMultiJoint({loadedB: 0, asAdmin: true}), "homeWaitingData(D.hosts)");
    ok(mjAdm.waitTotal === 125, `管理员视角总览总数也应严格为 125，实际 ${mjAdm.waitTotal}`);

    const mjPlus5 = run(mkMultiJoint({loadedB: 0, nonPoolMy: 5}), "homeWaitingData(D.hosts)");
    ok(mjPlus5.myWaitTotal === 130 && mjPlus5.waitTotal === 130 && mjPlus5.myOmitted === 5,
      `多联合清单 125 + 池外个人 5 应得 130，实际 ${JSON.stringify({mt: mjPlus5.myWaitTotal, wt: mjPlus5.waitTotal, mo: mjPlus5.myOmitted})}`);

    const mjPlain = run(mkMultiJoint({loadedB: 0, plainDomain: 2, plainOnPoolHost: false}), "homeWaitingData(D.hosts)");
    ok(mjPlain.myWaitTotal === 127 && mjPlain.waitTotal === 127,
      `普通 domain 清单（池外机）应正常计入池外等待得 127，实际 ${JSON.stringify({mt: mjPlain.myWaitTotal, wt: mjPlain.waitTotal})}`);

    const mjPlainOnPool = run(mkMultiJoint({loadedB: 0, plainDomain: 1, plainOnPoolHost: true}), "homeWaitingData(D.hosts)");
    ok(mjPlainOnPool.myWaitTotal === 126 && mjPlainOnPool.waitTotal === 126,
      `普通 domain 清单（池成员机）不得被误吞，应得 126，实际 ${JSON.stringify({mt: mjPlainOnPool.myWaitTotal, wt: mjPlainOnPool.waitTotal})}`);

    const mjHidden = run(mkMultiJoint({loadedB: 0, hiddenJoint: 1}), "homeWaitingData(D.hosts)");
    ok(mjHidden.myWaitTotal === 126 && mjHidden.waitTotal === 126,
      `无可见授权池的联合等待行不得被误吞，应得 126，实际 ${JSON.stringify({mt: mjHidden.myWaitTotal, wt: mjHidden.waitTotal})}`);
  });

  t("joint", "新增联合诊断原因（model / profile / unknown）展示清晰且无裸 code", () => {
    const pjDiag = JSON.parse(JSON.stringify(PJ));
    pjDiag.jobs = [
      {...pjDiag.jobs[2], id: "j_model", nofit_reason: "model", blocked_why: ""},
      {...pjDiag.jobs[2], id: "j_profile", nofit_reason: "profile", blocked_why: ""},
      {...pjDiag.jobs[2], id: "j_unknown", nofit_reason: "unknown", blocked_why: ""},
    ];
    const PG = pjCtx(pjDiag, ctx.EVN);
    run(PG, 'SS.set("jobsOpen", true); render();');
    const html = app(PG);
    const modelHtml = html.match(/<tr id="job-j_model"[\s\S]*?<\/tr>/)?.[0] || "";
    const profileHtml = html.match(/<tr id="job-j_profile"[\s\S]*?<\/tr>/)?.[0] || "";
    const unknownHtml = html.match(/<tr id="job-j_unknown"[\s\S]*?<\/tr>/)?.[0] || "";
    has(modelHtml, "联合清单不支持 GPU 型号限制");
    has(profileHtml, "缺少显存画像");
    has(unknownHtml, "规格或显存画像尚未确认");
    for (const [label, seg, code] of [["model", modelHtml, "model"], ["profile", profileHtml, "profile"], ["unknown", unknownHtml, "unknown"]]) {
      const textOnly = seg.replace(/data-nofit="[^"]*"/g, "").replace(/<[^>]+>/g, " ");
      ok(!new RegExp(`\\b${code}\\b`).test(textOnly), `${label} 诊断不得把裸英文 code 暴露到可见文案: ${textOnly}`);
    }
    const C = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    for (const [code, zh] of [["model", "不支持型号限制"], ["profile", "缺显存画像"], ["unknown", "规格待确认"]]) {
      const meta = run(C, `waitStateMeta({nofit_reason: "${code}"})`);
      ok(meta.code === "nofit" && meta.label === zh && !meta.why.includes(code), `waitStateMeta(${code}) 异常: ${JSON.stringify(meta)}`);
    }
  });

  t("joint", "英文词典零汉字残留且新增 CSS 不引入超宽固定像素", () => {
    for (const dom of ["common", "admin", "member", "help"]) {
      const txt = fs.readFileSync(path.join(ROOT, "labmon", "locales", "en", `${dom}.json`), "utf8");
      ok(!/[\u4e00-\u9fff]/.test(txt), `en/${dom}.json 不得残留汉字`);
    }
    for (const cssFile of ["overview.css", "page.css"]) {
      const css = fs.readFileSync(path.join(ROOT, "labmon", cssFile), "utf8");
      const jointSec = css.slice(css.indexOf("同盘多池联合清单")).replace(/@media\s*\([^)]*\)/g, "");
      ok(jointSec.length > 0, `${cssFile} 应包含联合清单样式段`);
      const widths = [...jointSec.matchAll(/\b(?:min-width|width)\s*:\s*(\d+)px/g)].map(m => +m[1]);
      ok(widths.every(w => w <= 300), `${cssFile} 联合清单样式不得含超宽固定像素（375px 溢出风险）: ${widths.join(",")}`);
    }
  });

  const EXPAND_FIXTURE = {
    limit: 20,
    items: [
      {project: "proj-a", pool: "pool-east", root: "/example/proj-a", jobs: "r1.txt", target_pools: ["pool-east", "pool-west"], revision: "rev-r1", status: "ready", reason: "可立即扩池"},
      {project: "proj-a", pool: "pool-west", root: "/example/proj-a", jobs: "r2.txt", target_pools: ["pool-east", "pool-west"], auto_expand: true, revision: "rev-r2", status: "ready", reason: "可立即扩池"},
      {project: "proj-b", pool: "pool-east", root: "/example/proj-b", jobs: "run1.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: "rev-run1", status: "running", reason: "在跑任务结束后可扩池"},
      {project: "proj-b", pool: "pool-west", root: "/example/proj-b", jobs: "dr1.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: "rev-dr1", status: "draining", reason: "停止补位，等待在跑任务结束"},
      {project: "proj-a", pool: "pool-east", root: "/example/proj-a", jobs: "blk1.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: null, status: "blocked", reason: "请先升级池内所有 worker，再扩池"},
      {project: "proj-b", pool: "pool-east", root: "/example/proj-b", jobs: "skp1.txt", target_pools: [], auto_expand: false, revision: null, status: "skipped", reason: "原登记缺失、陈旧或不唯一"},
    ],
  };

  t("joint", "存量扩池入口按内网管理员显隐，普通用户与公网只读隐藏且禁开抽屉", () => {
    const adm = accCtx(OV, {...ADMIN_ME, name: "boss", entry: "lan", scopes: ["admin"], account: true, write: true, ops: true});
    const admHtml = page(adm, "#/pool");
    has(admHtml, 'data-drw="#/pool/expand"');
    ok(run(adm, 'canOpenDrawer({drw: {k: "poolexpand", id: ""}})'), "内网管理员应允许打开存量扩池抽屉");
    const pub = accCtx(OV, {...ADMIN_ME, name: "boss", entry: "public", scopes: ["admin"], account: true, write: true, ops: false});
    ok(!page(pub, "#/pool").includes('data-drw="#/pool/expand"'), "公网视图不应显示存量扩池按钮");
    ok(!run(pub, 'canOpenDrawer({drw: {k: "poolexpand", id: ""}})'), "公网视图不得打开存量扩池抽屉");
    const usr = accCtx(OV, {...USER_ME, name: "amy", admin: false, entry: "lan", scopes: ["read"], pools: ["pool:pool-east", "pool:pool-west"]});
    ok(!page(usr, "#/pool").includes('data-drw="#/pool/expand"'), "普通用户不应显示存量扩池按钮");
    ok(!run(usr, 'canOpenDrawer({drw: {k: "poolexpand", id: ""}})'), "普通用户不得打开存量扩池抽屉");
    const empty = JSON.parse(JSON.stringify(OV));
    empty.pool = {pools: []};
    const admEmpty = accCtx(empty, {...ADMIN_ME, name: "boss", entry: "lan", scopes: ["admin"], account: true, write: true, ops: true});
    ok(!page(admEmpty, "#/pool").includes('data-drw="#/pool/expand"'), "零池空态不显示存量扩池按钮");
  });

  ta("joint", "存量扩池抽屉预览分组、默认仅勾 ready、软排空开关及取消排空", async () => {
    const calls = [];
    const previewData = structuredClone(EXPAND_FIXTURE);
    const fetch = async (url, opts) => {
      const body = opts?.body ? JSON.parse(opts.body) : null;
      calls.push({url, method: opts?.method || "GET", body});
      if (url === "api/pools/expand/preview") return {ok: true, status: 200, json: async () => structuredClone(previewData)};
      if (url === "api/pools/expand/apply") {
        const res = body.items.map(it => it.jobs === "run1.txt"
          ? {...it, auto_expand: false, status: body.drain_running ? "draining" : "running", reason: body.drain_running ? "停止补位，等待在跑任务结束" : "在跑任务结束后可扩池"}
          : {...it, auto_expand: it.jobs === "r2.txt", status: "expanded", reason: "已扩池"});
        return {ok: true, status: 200, json: async () => ({items: res})};
      }
      if (url === "api/pools/expand/cancel") {
        return {ok: true, status: 200, json: async () => ({items: body.items.map(it => ({...it, auto_expand: false, status: "cancelled", reason: "已取消排空"}))})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(OV)};
    };
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, name: "boss", entry: "lan", scopes: ["admin"], account: true, write: true, ops: true}, live: true, fetch});
    page(C, "#/pool/expand");
    await new Promise(r => setTimeout(r, 15));
    const html = el(C, "drwp").innerHTML;
    ok(!html.includes("<select"), "存量扩池抽屉不得使用原生 <select>");
    clean(html, "存量扩池抽屉");
    has(html, "全部"); has(html, "可扩池"); has(html, "运行中"); has(html, "排空中"); has(html, "受阻/跳过");
    has(html, "已选 2 份"); has(html, "自动扩池"); has(html, "原登记缺失、陈旧或不唯一");
    ok(!html.includes("锁定单池"), "扩池抽屉不得残留锁定单池文案");
    ok(run(C, "PEX.sel.has(pexKey(PEX.items[0]))"), "无 auto_expand 标记的历史存量清单应可默认勾选扩池");
    ok(run(C, "PEX.drainRunning === false"), "软排空开关默认必须关闭");
    ok(run(C, "PEX.sel.size === 2"), "默认仅应勾选 2 份 ready 项");
    run(C, 'poolExpandInput({dataset: {pexf: "item", key: pexKey(PEX.items[2])}, checked: true})');
    has(el(C, "drwp").innerHTML, "未启用软排空时");
    run(C, 'poolExpandInput({dataset: {pexf: "drainRunning"}, checked: true})');
    await run(C, 'poolExpandAct("apply")');
    const applyCall = calls.find(c => c.url === "api/pools/expand/apply");
    ok(applyCall && applyCall.body.drain_running === true && applyCall.body.items.length === 3, "提交载荷应带 drain_running: true 且含 3 份");
    ok(Object.keys(applyCall.body.items[0]).sort().join(",") === "jobs,pool,project,revision,root,target_pools", "仅回传完整六身份字段");
    ok(applyCall.body.items[0].target_pools.join(",") === "pool-east,pool-west", "不得修改 target_pools");
    const afterApply = el(C, "drwp").innerHTML;
    has(afterApply, "最近一次扩池回执"); has(afterApply, "已扩池 2"); has(afterApply, "排空中 1");
    ok(calls.filter(c => c.url === "api/pools/expand/preview").length >= 2, "写操作完成后应重新拉取预览");
    await run(C, 'poolExpandAct("cancelone", {key: pexKey(PEX.items[3])})');
    const cancelCall = calls.find(c => c.url === "api/pools/expand/cancel");
    ok(cancelCall && !("drain_running" in cancelCall.body) && cancelCall.body.items.length === 1, "取消排空不应传 drain_running 且回传单份六字段");
    has(el(C, "drwp").innerHTML, "最近一次取消排空回执"); has(el(C, "drwp").innerHTML, "已取消 1");
    run(C, 'poolExpandLeave()');
    ok(run(C, "PEX === null"), "离开抽屉应清理 PEX 状态");
  });

  ta("joint", "存量扩池按 limit 串行分批并保留混合状态回执与部分失败错误", async () => {
    let inFlight = 0, maxInFlight = 0, applySeq = 0;
    const batches = [];
    const many = {
      limit: 2,
      items: [0, 1, 2, 3, 4].map(i => ({
        project: "proj-a", pool: "pool-east", root: "/example/proj-a", jobs: `b${i}.txt`,
        target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: `rev-${i}`, status: "ready", reason: "可立即扩池",
      })),
    };
    const fetch = async (url, opts) => {
      if (url === "api/pools/expand/preview") return {ok: true, status: 200, json: async () => structuredClone(many)};
      if (url === "api/pools/expand/apply") {
        const body = JSON.parse(opts.body);
        inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
        batches.push(body.items.map(x => x.jobs));
        await new Promise(r => setTimeout(r, 8));
        inFlight--;
        const idx = applySeq++;
        if (idx === 0) return {ok: true, status: 200, json: async () => ({items: [{...body.items[0], status: "expanded", reason: "已扩池"}, {...body.items[1], status: "blocked", reason: "有认领"}]})};
        if (idx === 1) return {ok: true, status: 200, json: async () => ({items: [{...body.items[0], status: "pending", reason: "授权待确认"}, {...body.items[1], status: "skipped", reason: "资格变化"}]})};
        return {ok: false, status: 409, json: async () => ({error: "登记状态冲突"})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(OV)};
    };
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, name: "boss", entry: "lan", scopes: ["admin"], account: true, write: true, ops: true}, live: true, fetch});
    page(C, "#/pool/expand");
    await new Promise(r => setTimeout(r, 15));
    await run(C, 'poolExpandAct("apply")');
    ok(maxInFlight === 1, `分批必须严格串行（maxInFlight=1），实际 ${maxInFlight}`);
    ok(JSON.stringify(batches) === JSON.stringify([["b0.txt", "b1.txt"], ["b2.txt", "b3.txt"], ["b4.txt"]]), `应按 limit=2 分 3 批，实际 ${JSON.stringify(batches)}`);
    const html = el(C, "drwp").innerHTML;
    clean(html, "分批回执");
    has(html, "已完成前 4 份回执"); has(html, "登记状态冲突");
    has(html, "已扩池 1"); has(html, "暂时阻止 1"); has(html, "等待确认 1"); has(html, "已跳过 1");
    has(html, "有认领"); has(html, "授权待确认"); has(html, "资格变化");
  });

  ta("joint", "存量扩池仅 running 时显隐 selTools、全选运行中不自动开软排空及保存池快捷链接", async () => {
    const onlyRunning = {
      limit: 20,
      items: [
        {project: "proj-b", pool: "pool-east", root: "/example/proj-b", jobs: "run1.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: "rev-run1", status: "running", reason: "在跑任务结束后可扩池"},
        {project: "proj-b", pool: "pool-west", root: "/example/proj-b", jobs: "run2.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: "rev-run2", status: "running", reason: "在跑任务结束后可扩池"},
        {project: "proj-b", pool: "pool-east", root: "/example/proj-b", jobs: "no-rev.txt", target_pools: ["pool-east", "pool-west"], auto_expand: false, revision: null, status: "running", reason: "在跑任务结束后可扩池"},
      ],
    };
    const poolOpts = {
      pools: [
        {id: "pool-east", label: "东区 A 池", hosts: ["srv-east-1"], members: ["*"], member_weights: {}, exclusive: false, worker_home: "/data/labmon", lists: 0},
        {id: "pool-west", label: "西区 B 池", hosts: ["srv-west-1"], members: ["*"], member_weights: {}, exclusive: false, worker_home: "/data/labmon", lists: 0},
      ],
      hosts: [
        {id: "srv-east-1", label: "东区节点 1", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-east"},
        {id: "srv-west-1", label: "西区节点 1", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-west"},
      ],
      fleet_servers: [],
      users: [{name: "amy", fleet_person: "Amy"}],
      admins: [{name: "boss", fleet_person: "Boss"}],
    };
    const fetch = async (url) => {
      if (url === "api/pools/expand/preview") return {ok: true, status: 200, json: async () => structuredClone(onlyRunning)};
      if (url.startsWith("api/pools/options")) return {ok: true, status: 200, json: async () => structuredClone(poolOpts)};
      if (url === "api/pools/save") return {ok: true, status: 200, json: async () => ({msg: "已保存"})};
      return {ok: true, status: 200, json: async () => structuredClone(OV)};
    };
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, name: "boss", entry: "lan", scopes: ["admin"], account: true, write: true, ops: true}, live: true, fetch});
    page(C, "#/pool/expand");
    await new Promise(r => setTimeout(r, 15));
    const initHtml = el(C, "drwp").innerHTML;
    has(initHtml, "pex-sel-tools");
    has(initHtml, 'data-pex="selrunning"');
    ok(!initHtml.includes('data-pex="selready"'), "无 ready 项时不应显示全选可扩池按钮");
    has(initHtml, "已选 0 份");
    await run(C, 'poolExpandAct("selrunning")');
    ok(run(C, "PEX.sel.size === 2"), "应仅勾选 2 份具备完整身份的可选 running 项");
    ok(run(C, "PEX.drainRunning === false"), "点击全选运行中不得自动开启软排空开关");
    has(el(C, "drwp").innerHTML, "已选 2 份");
    has(el(C, "drwp").innerHTML, "未启用软排空时");

    // 验证 api/pools/save 成功后管理员横幅带 #/pool/expand 快捷链接，公网视图不渲染该链接
    page(C, "#/pool/edit/pool-east");
    await new Promise(r => setTimeout(r, 15));
    await run(C, 'poolAct("save")');
    const savedHtml = page(C, "#/pool/public/pool-east");
    has(savedHtml, "已保存");
    has(savedHtml, 'href="#/pool/expand"');
    has(savedHtml, 'data-drw="#/pool/expand"');
    has(savedHtml, "去存量扩池");
    run(C, 'ME = {...ME, entry: "public", ops: false};');
    const pubHtml = page(C, "#/pool/public/pool-east");
    ok(!pubHtml.includes("#/pool/expand"), "公网视图横幅不得显示存量扩池快捷链接");
  });
};
