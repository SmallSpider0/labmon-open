// #1861 PR-2：清单单机并发上限 per_host 展示、编辑提交契约、等待态 info 呈现与中英文回归测试
"use strict";

module.exports = function register(ctx) {
  const {t, ta, ok, has, run, el, mkCtx, ovSrc, pjCtx, page, USER_ME, J, clean} = ctx;
  const OV = J("overview_per_host.json");
  const PJ = J("project_per_host.json");
  const HAN = /[\u4e00-\u9fff]/;
  const userMe = {...USER_ME, name: "amy", admin: false, account: true, write: true,
    hosts: ["srv-east-1", "srv-west-1"], pools: ["pool:pool-east", "pool:pool-west"], own: ["proj-a", "proj-b"]};

  t("per_host", "common.js 唯一 helper 格式化、校验、能力判定与缺字段语义", () => {
    const C = mkCtx(ovSrc, structuredClone(OV), {hash: "#/p/proj-a/manage", filename: "overview.js", me: userMe});
    ok(run(C, "queuePerHostValue(2) === 2"), "合法正整数应原样返回");
    for (const bad of [0, -1, 33, 1.5, null, undefined, "2", true]) {
      ok(run(C, `queuePerHostValue(${JSON.stringify(bad)}) === null`), `非法值 ${String(bad)} 应返回 null`);
    }
    ok(run(C, 'queuePerHostText(2) === "每机≤2"'), "中文文案应为 每机≤2");
    ok(run(C, 'queuePerHostText(null) === ""'), "未设时应返回空串");
    ok(run(C, 'queuePerHostBadge(2).includes(\'data-per-host="2"\') && queuePerHostBadge(2).includes("b-info")'), "徽标应为 info 色调");
    ok(run(C, 'queueLimitBadgesHtml(1, null) === ""'), "par=1 且未设 per_host 不应渲染噪音徽标");
    const split = run(C, "queueLimitBadgesHtml(4, 2)");
    has(split, 'data-par="4"'); has(split, "总≤4");
    has(split, 'data-per-host="2"'); has(split, "每机≤2");

    // 输入校验：允许 0（allowZero）、允许空（allowEmpty）、拒绝小数/超上限/负数/非数字
    ok(run(C, 'parseQueueParInput("", {allowZero: true, allowEmpty: true}).empty === true'), "允许空时返回 empty");
    ok(run(C, 'parseQueueParInput("0", {allowZero: true}).value === 0'), "允许 0 时返回 0");
    ok(run(C, 'parseQueueParInput("32", {allowZero: true}).value === 32'), "上限 32 应合法");
    for (const bad of ["33", "-1", "1.5", "abc", "1e1"]) {
      ok(!run(C, `parseQueueParInput(${JSON.stringify(bad)}, {allowZero: true}).ok`), `非法输入 ${bad} 应被拒绝`);
    }
    ok(!run(C, 'parseQueueParInput("0", {allowZero: false}).ok'), "par 不允许 0");

    // 能力检测：缺失 per_host1 返回 ready=false；无 caps 字段视为 unknown 不误阻断
    ok(run(C, "queuePerHostCapCheck([D.hosts[0]]).ready === true"), "声明 per_host1 应 ready");
    ok(run(C, "queuePerHostCapCheck([D.hosts[1]]).ready === false"), "缺少 per_host1 应标记未就绪");
    ok(run(C, 'queuePerHostCapCheck([{id: "x", status: {}}]).unknown === true'), "缺 caps 应视作 unknown");
    ok(run(C, 'queuePerHostCapCheck([{id: "x", status: {}}]).ready === true'), "缺 caps 不误阻断");

    // queueLimitsOf 区分“字段存在为 null”与“缺字段”
    ok(run(C, 'queueLimitsOf({host: "domain", state: "pool"}, {project: "proj-a", root: "/shared/proj-a", jobs: "jobs/batch.txt", per_host: null}, {par: 4, per_host: 2}).perHost === null'),
      "显式 per_host:null 不得回退旧车道值");
    ok(run(C, 'queueLimitsOf({host: "domain", state: "pool"}, {project: "proj-a", root: "/shared/proj-a", jobs: "jobs/batch.txt"}, {par: 4, per_host: 2}).perHost === 2'),
      "缺字段时允许回退车道 per_host");
  });

  ta("per_host", "项目页管理抽屉：展示分离、调并发浮窗契约、能力提示与回执更新", async () => {
    const calls = [];
    let parReply = {ok: true, old_par: 3, par: 3, old_per_host: 1, per_host: 2};
    const snap = structuredClone(OV);
    const C = mkCtx(ovSrc, snap, {
      hash: "#/p/proj-a/manage",
      filename: "overview.js",
      me: userMe,
      fetch: async (url, opt) => {
        const body = opt?.body ? JSON.parse(opt.body) : null;
        calls.push({url, body});
        if (url.includes("overview.json")) return {ok: true, status: 200, json: async () => snap};
        if (url === "api/queue/par") {
          const rq = snap.regs.find(r => r.host === body?.host)?.queues?.find(q => q.jobs === body?.jobs && q.project === body?.project);
          const sq = snap.hosts.find(h => h.id === body?.host)?.status?.queues?.find(q => q.jobs === body?.jobs && q.project === body?.project);
          const ln = snap.projects.find(p => p.id === body?.project)?.lanes?.find(l => l.queue === body?.jobs && l.host === body?.host);
          if (Object.prototype.hasOwnProperty.call(parReply, "per_host")) {
            if (rq) rq.per_host = parReply.per_host ?? null;
            if (sq) sq.per_host = parReply.per_host ?? null;
            if (ln) ln.per_host = parReply.per_host ?? null;
          }
          if (parReply.par != null) {
            if (sq) sq.par = parReply.par;
            if (ln) ln.par = parReply.par;
          }
          return {ok: true, status: 200, json: async () => parReply};
        }
        return {ok: true, status: 200, json: async () => ({ok: true, host: "domain", entry: "domain", pools: ["pool-east", "pool-west"], per_host: body?.per_host ?? null})};
      },
    });
    const mHtml = page(C, "#/p/proj-a/manage");
    clean(mHtml, "proj-a 管理抽屉");
    ok(!/<select\b/i.test(mHtml), "管理抽屉不得使用原生 <select>");
    has(mHtml, 'data-par="4"'); has(mHtml, "总≤4");
    has(mHtml, 'data-per-host="2"'); has(mHtml, "每机≤2");
    has(mHtml, 'data-par="3"'); has(mHtml, 'data-per-host="1"');
    has(mHtml, "调并发");
    // 未设 per_host 且 par=1 的清单行不应出现噪音徽标
    const plainChunk = mHtml.slice(mHtml.indexOf("jobs/plain.txt"), mHtml.indexOf("jobs/plain.txt") + 400);
    ok(plainChunk.length > 20 && !plainChunk.includes("data-per-host=") && !plainChunk.includes("data-par="),
      "par=1 且未设 per_host 的清单行不应渲染噪音徽标");

    // 打开 srv-east-1 solo.txt 调并发浮窗：只改 per_host=2 时省略 par（保留旧 par）
    run(C, 'regAct("par", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    const popChunk = () => {
      const html = el(C, "drwp").innerHTML;
      const i = html.indexOf('class="rg-par-pop"');
      return i >= 0 ? html.slice(i, i + 900) : "";
    };
    const pop1 = popChunk();
    clean(pop1, "调并发浮窗");
    has(el(C, "drwp").innerHTML, 'class="dfold rg-q" data-rgfold="srv-east-1|proj-a" open', "打开调并发浮窗时所属 details 必须保持展开");
    has(pop1, "每机上限（可选）");
    has(pop1, 'data-regpar="perHost" value="1" placeholder="留空保持不变"');
    ok(!pop1.includes('data-per-host-warn="1"'), "具备 per_host1 的主机不应显示升级提示");
    // 新建清单表单默认选中同盘两池（含缺能力的 srv-west-1），应给出升级提示
    has(el(C, "drwp").innerHTML, 'data-per-host-warn="1"');
    run(C, 'POP.perHost = "2";');
    await run(C, 'regAct("pargo", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    const p1 = calls.find(c => c.url === "api/queue/par");
    ok(p1 && p1.body.per_host === 2 && !("par" in p1.body), `仅改 per_host 时应省略 par，实际 ${JSON.stringify(p1?.body)}`);
    has(el(C, "drwp").innerHTML, "每机 1→2");

    // 未改动任何值（par 相同且 per_host 留空或与原值相同）：不发请求且不误发清除
    calls.length = 0;
    run(C, 'regAct("par", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    run(C, 'POP.perHost = "";');
    await run(C, 'regAct("pargo", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    ok(calls.length === 0, `par 未变且 per_host 留空不应发请求，实际 ${JSON.stringify(calls)}`);
    has(popChunk(), "未修改任何并发设置");
    run(C, 'POP.perHost = "2";');
    await run(C, 'regAct("pargo", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    ok(calls.length === 0, `par 与 per_host 均未变不应发请求，实际 ${JSON.stringify(calls)}`);
    has(popChunk(), "未修改任何并发设置");
    run(C, 'POP = null; render(false);');

    // 已有 per_host=2 时仅改 par=5 且留空 per_host：省略 per_host 并本地保留 2
    calls.length = 0;
    parReply = {ok: true, old_par: 3, par: 5, old_per_host: 2, per_host: 2};
    run(C, 'regAct("par", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    run(C, 'POP.par = "5"; POP.perHost = "";');
    await run(C, 'regAct("pargo", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    ok(calls[0]?.url === "api/queue/par" && calls[0].body.par === 5 && !("per_host" in calls[0].body),
      `仅改 par 且 per_host 留空时应省略 per_host，实际 ${JSON.stringify(calls[0]?.body)}`);
    ok(run(C, 'D.regs.find(r => r.host === "srv-east-1").queues.find(q => q.jobs === "jobs/solo.txt").per_host === 2'),
      "留空 per_host 仅改 par 后本地应保留 per_host: 2");
    has(el(C, "drwp").innerHTML, "每机 2→2");

    // 显式输入 0 才发送 per_host: 0 清除上限（且省略 par）
    calls.length = 0;
    parReply = {ok: true, old_par: 5, par: 5, old_per_host: 2, per_host: null};
    run(C, 'regAct("par", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    run(C, 'POP.perHost = "0";');
    await run(C, 'regAct("pargo", {h: "srv-east-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/solo.txt"})');
    ok(calls[0]?.url === "api/queue/par" && calls[0].body.per_host === 0 && !("par" in calls[0].body),
      `显式输入 0 应传 per_host: 0 且省略 par，实际 ${JSON.stringify(calls[0]?.body)}`);
    has(el(C, "drwp").innerHTML, "每机 2→不限");

    // 缺少 per_host1 的主机：展示升级提示，允许 per_host >= par，清除 0 始终放行
    run(C, 'regAct("par", {h: "srv-west-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/legacy.txt"})');
    const warnPop = popChunk();
    has(warnPop, 'data-per-host-warn="1"');
    has(warnPop, "per_host1");
    run(C, 'POP.perHost = "4";');
    calls.length = 0;
    parReply = {ok: true, old_par: 2, par: 2, old_per_host: null, per_host: 4};
    await run(C, 'regAct("pargo", {h: "srv-west-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/legacy.txt"})');
    ok(calls[0]?.body?.per_host === 4, "应允许 per_host >= par 提交并由后端权威裁决");

    calls.length = 0;
    parReply = {ok: true, old_par: 2, par: 2, old_per_host: 4, per_host: null};
    run(C, 'regAct("par", {h: "srv-west-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/legacy.txt"})');
    run(C, 'POP.perHost = "0"; render(false);');
    ok(!popChunk().includes('data-per-host-warn="1"'), "输入 0 清除时不应再显示升级警告");
    await run(C, 'regAct("pargo", {h: "srv-west-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/legacy.txt"})');
    ok(calls[0]?.body?.per_host === 0, "缺能力主机仍必须放行 0 清除");

    // 新建与登记表单：留空省略 per_host，填正整数或 0 准确传入
    run(C, 'QN["proj-a"].jobs = "ph1.txt"; QN["proj-a"].par = "2"; QN["proj-a"].perHost = "";');
    const plEmpty = run(C, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!plEmpty.err && !("per_host" in plEmpty.body), "新建留空时必须省略 per_host");
    run(C, 'QN["proj-a"].perHost = "4";');
    const plGe = run(C, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!plGe.err && plGe.body.par === 2 && plGe.body.per_host === 4, "新建应允许 per_host >= par");
    run(C, 'QN["proj-a"].perHost = "0";');
    const plClr = run(C, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!plClr.err && plClr.body.per_host === 0, "新建填 0 应传 per_host: 0");
    run(C, 'qnAct("act:add", "proj-a"); QN["proj-a"].root = "/shared/proj-a"; QN["proj-a"].perHost = "3";');
    const plAdd = run(C, 'qnPayload(D.projects.find(x => x.id === "proj-a"))');
    ok(!plAdd.err && plAdd.url === "api/worker/add" && plAdd.body.per_host === 3, "登记已有清单应支持传入 per_host");
    run(C, 'QN["proj-a"].perHost = "1.5";');
    ok(!!run(C, 'qnPayload(D.projects.find(x => x.id === "proj-a"))').err, "小数 per_host 必须拦截");

    // 主机抽屉队列 tab：验证乐观更新后的 solo.txt（par=5 且已清除 per_host），再用原始快照验证 par=3 + per_host=1
    const hHtml = page(C, "#/host/srv-east-1");
    clean(hHtml, "主机抽屉队列");
    const qTabAfter = run(C, 'hostRecTabs(D.hosts[0]).find(x => x.id === "queues").body()');
    clean(qTabAfter, "主机抽屉队列 tab（更新后）");
    has(qTabAfter, 'data-par="5"');
    const qSoloAfter = qTabAfter.slice(qTabAfter.indexOf("jobs/solo.txt"), qTabAfter.indexOf("jobs/solo.txt") + 320);
    ok(qSoloAfter.length > 20 && !qSoloAfter.includes("data-per-host="), "清除 per_host 后主机队列 tab 应不再显示每机徽标");
    const C0 = mkCtx(ovSrc, structuredClone(OV), {hash: "#/host/srv-east-1", filename: "overview.js", me: userMe});
    const qTabHtml = run(C0, 'hostRecTabs(D.hosts[0]).find(x => x.id === "queues").body()');
    clean(qTabHtml, "主机抽屉队列 tab（初始）");
    has(qTabHtml, 'data-par="3"'); has(qTabHtml, 'data-per-host="1"');
    const qPlain = qTabHtml.slice(qTabHtml.indexOf("jobs/plain.txt"), qTabHtml.indexOf("jobs/plain.txt") + 320);
    ok(qPlain.length > 20 && !qPlain.includes("data-per-host="), "主机队列 tab 未设 per_host 行不应渲染噪音徽标");
    const wHtml = page(C, "#/pool/public/pool-east");
    clean(wHtml, "池等待表");
    has(wHtml, 'class="badge b-info">本机并发已满</span>');
    ok(!wHtml.includes('badge b-bad">本机并发已满') && !wHtml.includes('badge b-warn">本机并发已满'),
      "per_host 等待态不得误显红态或黄态");

    // 375px 窄屏渲染
    C.innerWidth = 375; C.innerHeight = 812;
    const narrow = page(C, "#/p/proj-a/manage");
    clean(narrow, "窄屏管理抽屉");
    has(narrow, 'data-per-host="2"');
  });

  t("per_host", "独立项目页车道分离展示、顶栏悬停、info 等待原因与英文零汉字", () => {
    const P = pjCtx(structuredClone(PJ), []);
    run(P, 'SS.set("jobsOpen", true); render(); drawTimeline();');
    const pHtml = el(P, "app").innerHTML;
    const tlWide = el(P, "tlbox").innerHTML;
    clean(pHtml, "per_host 项目页");
    clean(tlWide, "per_host 宽屏时间线");
    has(tlWide, ">并行 2/4 · 2 台 · 每机≤2</text>");
    has(tlWide, "每机≤1");
    has(pHtml, "最多 4 行 · 每机≤2");
    has(pHtml, 'data-nofit="per_host" data-wait-tone="info"');
    has(pHtml, 'class="sm j-blk is-info"');
    has(pHtml, "本机已跑满这条清单的并发上限 2/2");

    // 375px 窄屏项目页：副标签逐级退让保住并发与每机数字不被截断，单行车道优先保住原车道名不被「(每机≤1)」挤没
    const subCompact = run(P, 'parTagFit(D.lanes.find(l => l.id === "lane-j"), 96)');
    ok(run(P, `textW(${JSON.stringify(subCompact)}) <= 96 * 1.15`), `窄屏副标签宽度应受左栏约束，实际 ${subCompact}`);
    ok(subCompact.includes("2/4") && subCompact.includes("2") && !subCompact.includes("…"), `窄屏副标签应使用紧凑短格式保住数字，实际 ${subCompact}`);
    ok(!subCompact.includes("2 台"), `窄屏副标签应先省略次要主机数，实际 ${subCompact}`);
    P.innerWidth = 375; P.innerHeight = 812;
    run(P, 'render(); drawTimeline();');
    const tlNarrow = el(P, "tlbox").innerHTML;
    clean(tlNarrow, "per_host 窄屏时间线");
    ok(!tlNarrow.includes("…o（每机≤1）") && !tlNarrow.includes("...o (每机≤1)"), "单行窄屏不得把车道名挤没只剩尾字母和 per_host");
    ok(tlNarrow.includes("单机一槽"), "单行窄屏应保留车道名主体");

    // 英文模式全链路零中文字符
    const enOv = structuredClone(OV);
    enOv.hosts[0].label = "East Node 1"; enOv.hosts[1].label = "West Node 1";
    enOv.pool.pools[0].label = "Pool East"; enOv.pool.pools[1].label = "Pool West";
    enOv.projects[0].title = "Proj A";
    enOv.projects[0].lanes.forEach((l, i) => { l.label = `Lane ${i}`; });
    enOv.regs[0].label = "Domain"; enOv.regs[1].label = "East Node 1"; enOv.regs[2].label = "West Node 1";
    enOv.regs[0].queues[0].joint_hint = "";
    enOv.pool.pools[0].queue.items = enOv.pool.pools[0].queue.items.map(x => ({
      ...x, why: x.state === "per_host" ? "本机已跑满这条清单的并发上限 2/2" : x.why,
    }));
    const enMe = {...userMe, lang: "en", resolved_lang: "en"};
    const E = mkCtx(ovSrc, enOv, {hash: "#/p/proj-a/manage", filename: "overview.js", me: enMe});
    run(E, 'setLangPref("en");');
    const enManage = page(E, "#/p/proj-a/manage");
    clean(enManage, "英文管理抽屉");
    has(enManage, "Total≤4"); has(enManage, "≤2/host"); has(enManage, "Limits");
    run(E, 'regAct("par", {h: "srv-west-1", p: "proj-a", root: "/shared/proj-a", jobs: "jobs/legacy.txt"})');
    const enPopAll = el(E, "drwp").innerHTML;
    const enPopIdx = enPopAll.indexOf('class="rg-par-pop"');
    const enPop = enPopIdx >= 0 ? enPopAll.slice(enPopIdx, enPopIdx + 900) : "";
    clean(enPop, "英文调并发浮窗");
    has(enPop, "Per-host cap (optional)"); has(enPop, "per_host1");
    has(enPop, 'placeholder="Leave blank to keep"');
    ok(!HAN.test(enPop), `英文调并发浮窗不得含汉字：${enPop}`);
    const enPool = page(E, "#/pool/public/pool-east");
    clean(enPool, "英文池等待表");
    has(enPool, 'class="badge b-info">Host limit reached</span>');
    ok(!enPool.includes("本机已跑满"), "英文等待气泡不得漏出中文原始 why");

    const enPj = structuredClone(PJ);
    enPj.title = "Proj A";
    enPj.hosts.forEach((h, i) => {
      h.label = h.id === "domain" ? "Shared Drive" : `Node ${i}`;
      h.pool_label = `Pool ${i}`;
      h.tags = [];
      h.unsupported = {};
    });
    enPj.lanes.forEach((l, i) => { l.label = `Lane ${i}`; });
    enPj.jobs.forEach(j => { if (j.dur_src) j.dur_src = "Est"; if (j.eta_source) j.eta_source = "Est"; });
    enPj.escalations = [];
    enPj.markers = [];
    const EP = pjCtx(enPj, [], {me: enMe});
    run(EP, 'setLangPref("en"); SS.set("jobsOpen", true); render(); drawTimeline();');
    const enPjHtml = el(EP, "app").innerHTML;
    const enTlHtml = el(EP, "tlbox").innerHTML;
    clean(enPjHtml, "英文项目页");
    clean(enTlHtml, "英文时间线");
    has(enTlHtml, ">Par 2/4 · 2 hosts · ≤2/host</text>");
    has(enTlHtml, "≤1/host");
    has(enPjHtml, "max 4 concurrent rows · ≤2/host");
    has(enPjHtml, "Waiting for this list to free a slot on this host.");
    ok(!HAN.test(enPjHtml) && !HAN.test(enTlHtml), `英文项目页不得含汉字：${(enPjHtml + enTlHtml).match(/.{0,12}[\u4e00-\u9fff].{0,12}/)?.[0]}`);
  });
};
