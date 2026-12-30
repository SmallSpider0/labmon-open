// #1847 PR-2：共有池单格任务时长上限前端交互、池卡徽标、队列阻塞、扩池提示与双语回归测试
"use strict";

module.exports = function register(ctx) {
  const {t, ta, ok, has, run, el, accCtx, pjCtx, page, ADMIN_ME, J, clean} = ctx;
  const OV = J("overview_pool_limit.json");
  const PJ = J("project_pool_limit.json");
  const PEX_LIM = J("pool_limit_expand_preview.json");
  const HAN = /[\u4e00-\u9fff]/;
  const admMe = {...ADMIN_ME, name: "boss", fleet_person: "Boss", account: true, write: true, ops: true, entry: "lan", scopes: ["admin"]};
  const OPTS = {
    pools: [
      {id: "pool-limit-4h", label: "限长 4h 池", hosts: ["srv-l1"], members: ["alice", "bob"], member_weights: {}, exclusive: true, max_job_min: 240, job_limit_status: "active", worker_home: "/data/labmon", lists: 0},
      {id: "pool-limit-custom", label: "限长自定义池", hosts: ["srv-l2"], members: ["alice"], member_weights: {}, exclusive: true, max_job_min: 90, job_limit_status: "pending", worker_home: "/data/labmon", lists: 0},
      {id: "pool-limit-upg", label: "待升级池", hosts: ["srv-l3"], members: ["alice"], member_weights: {}, exclusive: true, max_job_min: 120, job_limit_status: "upgrade", worker_home: "/data/labmon", lists: 0},
      {id: "pool-limit-err", label: "异常池", hosts: ["srv-l4"], members: ["alice"], member_weights: {}, exclusive: true, max_job_min: 60, job_limit_status: "error", worker_home: "/data/labmon", lists: 0},
      {id: "pool-open", label: "常规不限池", hosts: ["srv-l5"], members: ["alice"], member_weights: {}, exclusive: true, worker_home: "/data/labmon", lists: 0},
      {id: "pool-priv-nolimit", label: "本人私有池", owner: "boss", can_manage: true, hosts: ["srv-pv"], members: ["boss"], member_weights: {}, exclusive: true, worker_home: "/data/labmon", lists: 0},
    ],
    hosts: [
      {id: "srv-l1", label: "限长节点 1", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-limit-4h"},
      {id: "srv-l2", label: "限长节点 2", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-limit-custom"},
      {id: "srv-l3", label: "限长节点 3", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-limit-upg"},
      {id: "srv-l4", label: "限长节点 4", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-limit-err"},
      {id: "srv-l5", label: "常规节点 1", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-open"},
      {id: "srv-pv", label: "私人节点", worker_home: "/data/labmon", shared_root: "/data", gpus: 1, eligible: true, pool_id: "pool-priv-nolimit"},
    ],
    fleet_servers: [],
    users: [{name: "alice", fleet_person: "Alice"}, {name: "bob", fleet_person: "Bob"}],
    admins: [{name: "boss", fleet_person: "Boss"}],
  };
  const mkAdm = (hash = "#/pool", snap = OV, me = admMe) => {
    const A = accCtx(structuredClone(snap), me, hash);
    run(A, "POSTED = []; collectNow = () => {};");
    A.fetch = (u, o) => {
      if (String(u).startsWith("overview.json")) return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => structuredClone(snap)});
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, status: 200, json: async () => structuredClone(OPTS)});
      if (u === "api/pools/expand/preview") return Promise.resolve({ok: true, status: 200, json: async () => structuredClone(PEX_LIM)});
      const body = o?.body ? JSON.parse(o.body) : null;
      run(A, `POSTED.push(${JSON.stringify([u, body])})`);
      return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已保存", max_job_min: body?.max_job_min, job_limit_status: "pending"})});
    };
    return A;
  };
  const tick = () => new Promise(r => setTimeout(r, 0));

  t("pool_limit", "池卡限长徽标四态展示与个人池无入口（含窄屏检查）", () => {
    const A = mkAdm("#/pool/public/pool-limit-4h");
    const h4 = page(A, "#/pool/public/pool-limit-4h");
    clean(h4, "限长 4h 池");
    has(h4, 'data-pool-limit="240" data-pool-limit-st="active"'); has(h4, "准入 ≤ 4 小时");
    const hc = page(A, "#/pool/public/pool-limit-custom");
    has(hc, 'data-pool-limit="90" data-pool-limit-st="pending"'); has(hc, "准入 ≤ 90 分钟 · 待同步");
    const hu = page(A, "#/pool/public/pool-limit-upg");
    has(hu, 'data-pool-limit="120" data-pool-limit-st="upgrade"'); has(hu, "准入 ≤ 2 小时 · 需升级");
    const he = page(A, "#/pool/public/pool-limit-err");
    has(he, 'data-pool-limit="60" data-pool-limit-st="error"'); has(he, "准入 ≤ 1 小时 · 同步异常");
    ok(!page(A, "#/pool/public/pool-open").includes("data-pool-limit="), "不限长池不得显示限长徽标");
    ok(!page(A, "#/pool/public/pool-priv-nolimit").includes("data-pool-limit="), "个人池不得显示限长徽标");
    ok(!/<select\b/i.test(h4), "池卡不得使用原生 <select>");
    A.innerWidth = 375; A.innerHeight = 812;
    has(page(A, "#/pool/public/pool-limit-err"), 'data-pool-limit="60"', "375px 窄屏应正常渲染限长徽标");
  });

  ta("pool_limit", "编辑抽屉 5 档 .seg、自定义回显校验、保存载荷与个人池隐藏", async () => {
    const A = mkAdm("#/pool/new");
    page(A, "#/pool/new"); await tick();
    const newH = el(A, "drwp").innerHTML;
    clean(newH, "新建算力池抽屉");
    ok(!/<select\b/i.test(newH), "池抽屉禁用原生 <select>");
    for (const v of ["none", "60", "120", "240", "custom"]) has(newH, `data-pl="max_job_min" data-v="${v}"`);
    ok(run(A, 'PM.form.limitMode === "none"'), "新建默认不限");

    page(A, "#/pool/edit/pool-limit-4h"); await tick();
    ok(run(A, 'PM.form.limitMode === "240"'), "240 分钟应落在 4 小时档");
    page(A, "#/pool/edit/pool-limit-custom"); await tick();
    ok(run(A, 'PM.form.limitMode === "custom" && PM.form.limitCustom === "90"'), "90 分钟应回显为自定义 90");
    has(el(A, "drwp").innerHTML, "= 1.5 小时");
    has(el(A, "drwp").innerHTML, 'data-pool-limit-st="pending"');

    for (const bad of ["", "0", "-5", "12.5", "abc"]) {
      run(A, `poolInput({dataset: {plf: "limitCustom"}, value: ${JSON.stringify(bad)}}, "change")`);
      ok(!run(A, "poolLimitValue(PM.form).ok"), `非法值 ${bad} 必须校验失败`);
    }
    run(A, 'poolInput({dataset: {plf: "limitCustom"}, value: "180"}, "change")');
    has(el(A, "drwp").innerHTML, "= 3 小时");
    await run(A, 'poolAct("save", {})');
    const s1 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s1 && s1[1].max_job_min === 180, "保存载荷须带 max_job_min: 180");

    page(A, "#/pool/edit/pool-limit-4h"); await tick();
    run(A, 'POSTED = []; poolAct("max_job_min", {v: "none"})');
    await run(A, 'poolAct("save", {})');
    const s2 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s2 && s2[1].max_job_min === null, "切回不限须提交 max_job_min: null");

    page(A, "#/pool/edit/pool-priv-nolimit"); await tick();
    ok(!el(A, "drwp").innerHTML.includes('data-pl="max_job_min"'), "个人池不得展示限长配置");
    run(A, "POSTED = []");
    await run(A, 'poolAct("save", {})');
    const s3 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s3 && !("max_job_min" in s3[1]), "个人池保存载荷不得含 max_job_min");
  });

  ta("pool_limit", "队列跳过/阻塞原因、跨池去重、项目选池后缀与扩池限长徽标", async () => {
    const A = mkAdm("#/pool/public/pool-limit-custom");
    const hc = page(A, "#/pool/public/pool-limit-custom");
    has(hc, "超过时长上限"); has(hc, "缺少时长"); has(hc, "由其他池承接");
    has(hc, 'class="badge b-warn">超过时长上限</span>', "本池跳过但有合规池时应使用柔和 warn");
    const wm = run(A, "homeWaitingData(D.hosts)");
    const jSkip = wm.items.find(x => x.name === "j_skip");
    ok(jSkip && jSkip.joint_status === "expected" && jSkip.pool_id === "pool-open", "跨池去重应保留合规池 expected 行");
    const blockedRow = {name: "j_all_blk", project: "proj-a", root: "/shared/proj-a", queue: "jobs/lim.txt",
      pool_rank: 3, state: "job_too_long", nofit_reason: "job_too_long", joint: "jreg-lim", joint_status: "skipped",
      shared: "domain", gpu_n: 1, since: OV.generated - 60};
    const blkTbl = run(A, `waitingTable([${JSON.stringify(blockedRow)}], true, {flat: true, poolRank: true})`);
    has(blkTbl, "暂无合规池", "全池不合规时不得误显由其他池承接");
    ok(!blkTbl.includes("由其他池承接"), "全池不合规行不应包含由其他池承接");
    has(blkTbl, 'class="badge b-bad">超过时长上限</span>', "全池不合规时应保留 bad 警示");
    const blkSpecTbl = run(A, `waitingTable([${JSON.stringify({...blockedRow, state: "nofit", nofit_reason: "no_host", joint_status: "nofit"})}], true, {flat: true, poolRank: true})`);
    has(blkSpecTbl, "暂无合规池", "全池规格不足时也不得误显由其他池承接");
    ok(!blkSpecTbl.includes("由其他池承接"), "全池规格不足行不应包含由其他池承接");

    const P = pjCtx(PJ, []);
    run(P, 'SS.set("jobsOpen", true); render();');
    const pHtml = el(P, "app").innerHTML;
    clean(pHtml, "限长项目页");
    has(pHtml, 'data-nofit="job_too_long" data-limit-block="1"');
    has(pHtml, "预计运行 180 分钟，超过本池单格上限 60 分钟");
    has(pHtml, 'data-nofit="job_time_unknown" data-limit-block="1"');
    has(pHtml, "请填写 est_min 或选择不限时长的授权池。");

    const qnHtml = run(A, '(() => { const p = D.projects[0]; return qnTargetHtml(p, {mode: "auto", sel: new Set(), groupPools: [], drivePools: []}, projPoolMeta(p), "", "").html; })()');
    has(qnHtml, "（≤ 4 小时）");

    page(A, "#/pool/expand"); await tick();
    const expHtml = el(A, "drwp").innerHTML;
    clean(expHtml, "扩池限长预览");
    has(expHtml, 'data-pex-limit="1"'); has(expHtml, "限长 限长 4h 池 ≤ 4 小时");
    has(expHtml, "请填写 est_min 或选择不限时长的授权池。");
    const zhCanary = run(A, `waitStateMeta({state: "job_canary_wait"})`);
    ok(zhCanary.label === "等待同类试跑" && zhCanary.tone === "mute", "job_canary_wait 中文短码应正确映射");
    const zhEq = run(A, `jobRunGuardBadge({pool_max_job_min: 60, equiv_run_min: 25})`);
    has(zhEq, "等效 25/60m");
    const zhOvr = run(A, `jobRunGuardBadge({pool_max_job_min: 60, equiv_run_min: 61, overrun_triggered: true})`);
    has(zhOvr, 'data-overrun-guard="1"'); has(zhOvr, "已触上限 61/60m · 已拦同类");
    const migStop = run(A, `jobRunGuardBadge({pool_max_job_min: 120, migration: {state: "stopping", from_pool: "short", target_pool: "long", attempt: 1, equiv_run_min: 30, projected_min: 2400, intervals: 3, step: 30, total: 2400, limit_min: 120}})`);
    has(migStop, 'data-auto-migrate="stopping"'); has(migStop, "移池中 short → long"); has(migStop, "无需重提");
    const migQ = run(A, `jobMigrationBadge({state: "queued", attempt: 1, equiv_run_min: 30, projected_min: 2400, intervals: 3, step: 30, total: 2400, limit_min: 120})`);
    has(migQ, 'data-auto-migrate="queued"'); has(migQ, "已移池 短时池 → 待长池"); has(migQ, "不等同于已跑超限");
  });

  ta("pool_limit", "英文模式限长徽标、抽屉 5 档、阻塞兜底与扩池徽标零汉字残留", async () => {
    const enSnap = structuredClone(OV);
    enSnap.pool.pools.forEach((p, i) => { p.label = `Pool ${i}`; p.queue.items = p.queue.items.map(x => ({...x})); });
    enSnap.projects[0].title = "Proj A";
    const enMe = {...admMe, lang: "en", resolved_lang: "en"};
    const E = mkAdm("#/pool/public/pool-limit-custom", enSnap, enMe);
    run(E, 'setLangPref("en");');
    const cHtml = page(E, "#/pool/public/pool-limit-custom");
    has(cHtml, "Admit ≤ 90 min · Pending"); has(cHtml, "Too long"); has(cHtml, "No duration");
    ok(!HAN.test(cHtml.match(/data-pool-limit="90"[^>]*>[^<]+/)[0]), "英文池卡限长徽标不得含汉字");
    ok(!HAN.test(run(E, 'poolJobLimitBadge({max_job_min: 120, job_limit_status: "upgrade"})')), "英文需升级徽标不得含汉字");
    const items = enSnap.pool.pools.flatMap(p => p.queue.items);
    for (const state of ["job_time_unknown", "job_too_long"]) {
      const {why} = items.find(x => x.state === state);
      const translated = run(E, `waitRawWhyText({state: "${state}", why: ${JSON.stringify(why)}}, waitStateMeta({state: "${state}"}))`);
      has(translated, "est_min");
      ok(!HAN.test(translated), `${state} 英文默认等待原因不得含汉字`);
    }

    const enDrw = run(E, 'poolLimitSectionHtml({limitMode: "custom", limitCustom: "90"}, false, "", {max_job_min: 90, job_limit_status: "error"})');
    ok(!HAN.test(enDrw), "英文抽屉限长区块不得含汉字：" + enDrw);
    const enErr = run(E, 'poolLimitNorm("0").err');
    ok(!HAN.test(enErr), "英文限长校验错误不得含汉字");

    const enP = pjCtx(structuredClone(PJ), []);
    run(enP, 'setLangPref("en");');
    const blockedWhy = items.find(x => x.state === "job_time_unknown").why;
    const enBlk = run(enP, `jobBlockedHtml({nofit_reason: "job_time_unknown", blocked_why: ${JSON.stringify(blockedWhy)}})`);
    has(enBlk, "Set est_min"); ok(!HAN.test(enBlk), "英文项目页阻塞兜底不得含汉字：" + enBlk);
    const enDest = run(E, `waitWhereCell({name: "j_all_blk", project: "proj-a", joint: "jreg-lim", joint_status: "skipped", nofit_reason: "job_too_long"})`);
    has(enDest, "No eligible pool"); ok(!HAN.test(enDest), "英文全池不合规落机文案不得含汉字：" + enDest);
    const enCanary = run(E, `waitStateMeta({state: "job_canary_wait"})`);
    has(enCanary.label, "Canary wait"); ok(!HAN.test(enCanary.why), "job_canary_wait 英文说明不得含汉字");
    const enOvr = run(E, `jobRunGuardBadge({pool_max_job_min: 60, equiv_run_min: 61, overrun_triggered: true})`);
    has(enOvr, "Over limit 61/60m"); ok(!HAN.test(enOvr), "英文超限联锁徽标不得含汉字：" + enOvr);
    const enMig = run(E, `jobRunGuardBadge({pool_max_job_min: 120, migration: {state: "queued", from_pool: "short", target_pool: "long", attempt: 1, equiv_run_min: 30, projected_min: 2400, intervals: 3, step: 30, total: 2400, limit_min: 120}})`);
    has(enMig, "Migrated short"); has(enMig, "no resubmission is needed"); ok(!HAN.test(enMig), "英文自动移池徽标不得含汉字：" + enMig);
  });
};
