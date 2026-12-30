// 组内服务器、人员与共享盘、保活守护、批量续租、选规格/池余量/共有池 GUI 与自动运维检查。
"use strict";

function checkAutoOpsCss(ok, has, fs, path) {
  // 5. 移动端响应式排版样式断言（@media (max-width: 720px)）
  const ovHtml = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
  const m720 = ovHtml.slice(ovHtml.indexOf("@media (max-width: 720px)"));
  has(m720, ".ao-grid { grid-template-columns: minmax(0, 1fr);", "窄屏下自动运维表单网格应为单列纵向布局");
  has(m720, "text-align: left;", "窄屏下数字输入框应左对齐");
  has(m720, "width: 100%;", "窄屏下数字输入框应全宽自适应");
  has(m720, ".ao-body .sw { width: 44px; height: 26px; }", "窄屏下开关应增大触控点击区");
  has(m720, ".ao-foot-acts .btn { min-height: 40px;", "窄屏下底部操作栏按钮应具备足够触控区");
  ok(!ovHtml.includes(".auto-ops > summary.ao-sum"), "旧页内折叠卡片样式应已清理");
  ok(!ovHtml.includes(".pop:has(> .auto-form)"), "旧 autoCfgPop 浮层样式应已清理");
}

module.exports = function register(ctx) {
  const {fs, path, ok, t, ta, BAD, text, tips, clean, has, ovHtml, ovSrc, mkCtx, OV, OVE, RR, OVU, OVUP, NOW, H, run, fire, clickOn, leak, ADMIN_ME, ovCtx, el, side, drw, focusText, page, OWNER_ME, accCtx, O, J} = ctx;

  t("overview", "算力池双标签、一键定位、成员按池只读与独立机队列", () => {
    const snap = structuredClone(OVUP);
    const p = snap.pool.pools[0];
    const base = {active: true, gpus: 1, running: 1, queued: 2, weight: 1, cuse_sum: 10, deserved_pct: 50};
    p.crank_n = 2;
    p.user_stats = [{...base, name: "甲", self: true, user: "amy", crank: 1, puse: 3, used_pct: 30},
      {...base, name: "乙", other: true, crank: 2, puse: 7, used_pct: 70, gpu_h: 33, cpu_h: 77, avg_wait_s: 120}];
    snap.pool.pools.push({...structuredClone(p), id: "east", label: "东池", host_id: "pool:east"});
    const host = id => ({id, label: "共享" + id, worker_up: true, caps: {tenancy: "public", source: "hosts", link: "ssh", home: ["local", id]},
      shared_board: {id, user_stats: p.user_stats, crank_n: 2, custom_weights: id === "ha", online: true, gpus: 1, running: 1, queued: 1, free_gpus: 0, alloc_24h: 75, alloc_24h_cov: 4000, util_24h: 32, util_24h_cov: 4000},
      status: {info: {gpus: [{uuid: "G", i: 0, name: "A100", total: 40960, used: 1024}]},
        running: [{other: true, person: "乙", gpus: ["G"], t0: NOW - 500}],
        waiting: [{other: true, person: "丙", kind: "queue", gpu_n: 1, state: "wait", since: NOW - 600}]}});
    snap.hosts.push(host("ha"), host("hb"), {...host("hc"), pool_id: "east"});
    const C = accCtx(snap, {...OWNER_ME, pools: ["pool"], admin: false});
    const p0Id = p.id;
    const pools = page(C, "#/pool");
    clean(pools, "只读公平份额表");
    has(pools, '共有池<span class="ct">2'); has(pools, '共享主机<span class="ct">2');
    has(pools, 'class="ent-sw-bar sm num"');
    has(pools, `href="#/pool/public/${p0Id}"`); has(pools, 'href="#/pool/public/east"');
    has(pools, `id="board-${p0Id}"`); ok(!pools.includes('id="board-east"'), "共有池单选单显：默认仅渲染首个池");
    const tables = pools.split('<table class="schtbl">').slice(1).map(x => x.split("</table>")[0]);
    ok(tables.length === 1, "单选单显：每次仅渲染当前选中池的 1 张只读公平份额表");
    for (const table of tables) {
      has(table, "本池累计用量"); has(table, ">#2<"); has(table, "70%"); has(table, "/ 50%");
      has(table, "33"); has(table, "卡·时"); has(table, "77"); has(table, "核·时");
      ok(!/data-sch-grp|sch-tog|sch-act|>操作<|#\/p\//.test(table), "只有按人汇总");
    }
    const poolEast = page(C, "#/pool/public/east");
    has(poolEast, 'id="board-east"'); ok(!poolEast.includes(`id="board-${p0Id}"`), "直达 #/pool/public/east 仅渲染东池");
    has(poolEast, 'href="#/pool/public/east" data-ent-sw="1" data-ent-id="east" aria-current="page"');
    ok(run(C, 'withBg({}, route(DH.host("ha"), route())).bg') === "#/pool/public/east", "打开抽屉保留带池 ID 的底页地址");
    const poolFallback = page(C, "#/pool/public/nonexistent");
    has(poolFallback, `id="board-${p0Id}"`, "URL 目标池不存在时静默回落到首个共有池");
    // 切换胶囊点击写入 history.pushState（支持前进/后退），重复点击当前选中项不重复压栈
    const swCalls = [];
    const origPush = C.history.pushState;
    C.history.pushState = (st, t, u) => { swCalls.push(u); if (typeof u === "string" && u.startsWith("#")) C.location.hash = u; return origPush.call(C.history, st, t, u); };
    try {
      const aEast = {getAttribute: k => k === "href" ? "#/pool/public/east" : null, dataset: {entSw: "1"}, closest: sel => sel === 'a[href^="#/"]' ? aEast : null};
      fire(C, "click", aEast);
      ok(swCalls.length === 1 && swCalls[0] === "#/pool/public/east", "点击切换条胶囊应 pushState 到目标池：" + JSON.stringify(swCalls));
      fire(C, "click", aEast);
      ok(swCalls.length === 1, "重复点击当前选中胶囊不应重复压栈：" + JSON.stringify(swCalls));
    } finally { C.history.pushState = origPush; }
    // 窄屏横向切换条水平居中/露出当前激活项（仅改 scrollLeft，不触发整页 scrollIntoView）
    const swScrollRes = run(C, `(() => {
      const origQs = document.querySelector;
      const active = {getBoundingClientRect: () => ({left: 410, right: 520})};
      const list = {scrollWidth: 600, clientWidth: 360, scrollLeft: 0,
        getBoundingClientRect: () => ({left: 12, right: 372}),
        querySelector: sel => sel === '.ent-sw-item[aria-current="page"]' ? active : null};
      document.querySelector = sel => sel === "#view .ent-sw-list" ? list : origQs?.call(document, sel);
      try {
        syncEntitySwitcherScroll();
        const afterRight = list.scrollLeft;
        active.getBoundingClientRect = () => ({left: -30, right: 80});
        syncEntitySwitcherScroll();
        return {afterRight, afterLeft: list.scrollLeft};
      } finally { document.querySelector = origQs; }
    })()`);
    ok(swScrollRes.afterRight === 156 && swScrollRes.afterLeft === 106, "横向切换条仅调 scrollLeft 露出激活胶囊：" + JSON.stringify(swScrollRes));
    const shared = page(C, "#/pool/shared");
    clean(shared, "共享主机看板");
    has(shared, 'href="#/pool/shared" aria-current="page"'); has(shared, 'class="ent-sw-bar sm num"');
    has(shared, 'href="#/pool/shared/ha"'); has(shared, 'href="#/pool/shared/hb"');
    has(shared, 'id="board-host:ha"'); ok(!shared.includes('id="board-host:hb"'), "共享主机单选单显：默认仅渲染首台");
    has(shared, "独立共享"); has(shared, "主机详情 →"); has(shared, "pool-load-"); has(shared, "近 24h 占卡");
    has(shared, 'data-ph-range="7d"'); has(shared, 'class="jobtbl'); has(shared, 'class="waittbl');
    has(shared, "本机权重 · 竞争账仅计本机");
    has(shared, "本机累计用量"); has(shared, ">#2<");
    ok(!/共享hc|data-sch-grp|sch-act|添加共享主机|shared\/edit/.test(shared));
    const sharedHb = page(C, "#/pool/shared/hb");
    has(sharedHb, 'id="board-host:hb"'); ok(!sharedHb.includes('id="board-host:ha"'), "切到 #/pool/shared/hb 仅渲染 hb");
    has(sharedHb, "全员均分 · 竞争账仅计本机");
    has(sharedHb, 'href="#/pool/shared/hb" data-ent-sw="1" data-ent-id="hb" aria-current="page"');
    clickOn(C, "[data-ph-range]", {pid: "host:hb", phRange: "7d"});
    ok(run(C, 'poolHistState("host:hb").range === "7d" && poolHistState("host:ha").range === "24h"'));
    const sharedFallback = page(C, "#/pool/shared/gone");
    has(sharedFallback, 'id="board-host:ha"', "URL 共享主机不存在时静默回落到首台");
    has(page(C, "#/pool"), 'href="#/pool" aria-current="page"');
    ok(!page(accCtx(OVUP, OWNER_ME), "#/pool").includes('href="#/pool/shared"'));
    const only = accCtx({...snap, pool: null, hosts: [host("ha")]}, {...OWNER_ME, pools: [], admin: false});
    const single = page(only, "#/pool");
    has(el(only, "side").innerHTML, 'href="#/pool"'); has(single, "独立共享");
    ok(!single.includes("ent-sw-bar"), "仅 1 台共享主机时自动隐藏顶部单选切换条");
  });

  ta("overview", "共享主机从零添加、按机编辑与确认收回", async () => {
    const caps = {source: "hosts", home: ["local", "node"], tenancy: "public", link: "ssh", pool: null};
    const node = {id: "node", label: "固定机", standalone: true, caps, users: [], default_weight_pool: "pool", can_share: true};
    const snap = structuredClone(OV);
    snap.hosts = [node];
    snap.accounts = [{name: "alice", role: "user", person: "甲"}, {name: "bob", role: "user", person: "乙"}];
    const pool = {id: "pool", label: "主池", hosts: [], members: ["*"], member_weights: {alice: 2, bob: 3}};
    snap.pool = {pools: [{...pool, id: "east", label: "东池"}, pool]};
    const calls = [];
    const hosts = [node, {...node, id: "private", caps: {...caps, tenancy: "personal"}},
      {...node, id: "pool-node", pool_id: "east"}, {...node, id: "tmp", caps: {...caps, tenancy: "ephemeral"}},
      {...node, id: "local", can_share: false}, {...node, id: "opened", users: ["bob"]}];
    const fetch = async (url, opts) => {
      if (opts?.method === "PATCH") calls.push([url, JSON.parse(opts.body)]);
      return {ok: true, status: 200, json: async () => url === "api/hosts" ? {hosts} : snap};
    };
    const C = mkCtx(ovSrc, snap, {filename: "overview.js", me: ADMIN_ME, live: true, fetch});
    C.RR = RR;
    const open = async href => { page(C, href); await new Promise(r => setTimeout(r, 10)); return el(C, "drwp").innerHTML; };
    has(page(C, "#/pool"), '共享主机<span class="ct">0');
    has(page(C, "#/pool/shared"), 'data-drw="#/pool/shared/new"');
    const add = await open("#/pool/shared/new");
    clean(add, "添加共享主机"); has(add, "当前同步自 主池"); has(add, "全员开放");
    ok(!add.includes("<select"), "≤4 个共有池/独立主机时不得使用原生 <select>");
    has(add, 'data-extseg="weight_pool" data-val="east"', "共有池 ≤4 时使用紧凑单选胶囊");
    has(add, 'data-extseg="shared_host" data-val="node"', "独立主机 ≤4 时使用紧凑单选胶囊");
    ok(run(C, 'EXT.choices.map(h => h.id).join() === "node"'));
    ok(!/data-extf="ssh"|data-ext="delgo"/.test(add));
    // >4 个共有池时自动切换复用 filterMenu
    run(C, 'D.pool.pools.push({id:"p3",label:"池3"},{id:"p4",label:"池4"},{id:"p5",label:"池5"}); render(false)');
    const addMany = el(C, "drwp").innerHTML;
    ok(!addMany.includes("<select"), ">4 个共有池时仍不得回退原生 <select>");
    has(addMany, 'data-fmenu="ext:weight_pool"', ">4 个共有池时自动切换复用 filterMenu");
    run(C, 'D.pool.pools = D.pool.pools.slice(0, 2); render(false)');
    run(C, 'extSegAct("weight_pool", "east"); extSegAct("user_scope", "pick"); extInput({dataset:{extf:"ext_mem", v:"alice"}, checked:true}, "change")');
    await run(C, 'extAct("save")');
    ok(JSON.stringify(calls[0]) === '["api/hosts/external/node",{"users":["alice"],"weight_pool":"east"}]', JSON.stringify(calls));
    node.users = ["alice"]; node.weight_pool = "pool"; node.member_weights = {alice: 2};
    node.work_disk = {total: 1007 * 1024 ** 3, free: 954 * 1024 ** 3, work_b: 30 * 1024 ** 3, warn_gb: 20, stop_gb: 10};
    node.status = {info: {gpus: [{uuid: "G0", i: 0, name: "RTX 4090", total: 24576, used: 512}], nproc: 16, cpu_used: 2, mem: {limit: 64, used: 12, anon: 8, cache: 4}}, running: [], waiting: []};
    node.shared_board = {id: "node", gpus: 1, free_gpus: 1, sched_free_gpus: 1, online: true, members: ["alice"], weight_pool: "pool", weight_pool_label: "主池",
      user_stats: [{user: "alice", name: "甲", weight: 2, deserved: 1, gpus: 0, running: 0, queued: 1, projects: {"proj-a": {queued: 1}}}]};
    C.fixtureNode = node;
    run(C, 'D.hosts = [fixtureNode]');
    const board = page(C, "#/pool/shared");
    has(board, 'data-drw="#/pool/shared/edit/node"'); has(board, "权重同步自 主池 · 竞争账仅计本机");
    has(board, "成员：甲"); has(board, "pool-slim-bar"); has(board, "成员实时用量"); has(board, "×2");
    has(board, '<span class="pres-lbl">本地盘</span>'); has(board, "当前无在跑或排队任务");
    ok(!board.includes("bar big") && !board.includes("没有任务在跑。") && !board.includes("暂无等待任务"), "删掉旧大灰磁盘条与松散裸空态");
    ok(board.indexOf('data-drw="#/pool/shared/edit/node"') < board.indexOf("pool-host-link"), "✎ 编辑应为主操作在主机详情链接之前");
    has(board, 'data-sch-grp="host:node:alice"');
    clickOn(C, "[data-sch-grp]", {schGrp: "host:node:alice"});
    has(page(C, "#/pool/shared"), "proj-a");
    node.shared_board.user_stats = [];
    const idleBoard = page(C, "#/pool/shared");
    has(idleBoard, "成员实时用量"); has(idleBoard, "当前本机空闲，暂无成员占卡或排队");
    node.shared_board.user_stats = [{user: "alice", name: "甲", weight: 2, deserved: 1, gpus: 0, running: 0, queued: 1, projects: {"proj-a": {queued: 1}}}];
    const edit = await open("#/pool/shared/edit/node");
    has(edit, "编辑共享主机"); has(edit, "收回共享");
    run(C, 'extSegAct("weight_mode", "local"); extWeightSet("alice", 5)');
    await run(C, 'extAct("save")');
    ok(calls[1][1].weight_pool === null && JSON.stringify(calls[1][1].member_weights) === '{"alice":5}');
    ok(run(C, 'D.pool.pools[1].member_weights.bob === 3'));
    await open("#/pool/shared/edit/node");
    await run(C, 'extAct("withdraw")');
    has(el(C, "drwp").innerHTML, "确认收回共享"); ok(calls.length === 2);
    await run(C, 'extAct("save-confirm")');
    ok(JSON.stringify(calls[2]) === '["api/hosts/external/node",{"users":[]}]');
  });

  ta("overview", "无共有池时全员均分，未获操作权限时禁止打开共享表单", async () => {
    const node = {id: "node", can_share: true, users: [], member_weights: {alice: 4},
      caps: {source: "hosts", home: ["local", "node"], tenancy: "public", link: "ssh", pool: null}};
    const snap = {...structuredClone(OV), pool: null, hosts: [node], accounts: [{name: "alice", role: "user"}]};
    const blocked = accCtx(snap, {...ADMIN_ME, entry: "public", ops: false});
    ok(!page(blocked, "#/pool/shared").includes('data-drw="#/pool/shared/new"'));
    ok(!run(blocked, 'canOpenDrawer({drw:{k:"shared", id:"node"}})'));
    let saved;
    const fetch = async (url, opts) => {
      if (opts?.method === "PATCH") saved = JSON.parse(opts.body);
      return {ok: true, status: 200, json: async () => url === "api/hosts" ? {hosts: [node]} : snap};
    };
    const C = mkCtx(ovSrc, snap, {filename: "overview.js", me: ADMIN_ME, live: true, fetch});
    C.RR = RR;
    page(C, "#/pool/shared/new");
    await new Promise(r => setTimeout(r, 10));
    const html = el(C, "drwp").innerHTML;
    has(html, "恢复均分");
    ok(!html.includes('data-extseg="weight_pool"') && !html.includes('data-fmenu="ext:weight_pool"'));
    await run(C, 'extAct("pwreset")');
    await run(C, 'extAct("save")');
    ok(JSON.stringify(saved) === '{"users":["*"],"weight_pool":null,"member_weights":{}}');
  });

  t("overview", "待修服务器在卡片和提醒栏显示灰态，标记操作限内网管理员", () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm/srv/srv-e");
    const h = page(C, "#/hosts/scm");
    has(h, 'class="sm mut platform-fault-notes"');
    has(h, 'class="badge b-mute" data-hstate="down"');
    has(h, "已启用的保卡巡检照常");
    ok(!run(C, 'fleetAlerts().some(m => m.includes("srv-e") && m.includes("掉线"))'));
    const drwE = run(C, '(() => { POP = {k: "menu:srv-more", id: "srv-e"}; const s = srvDrawer("srv-e"); POP = null; return s; })()');
    has(drwE, "解除故障待修");
    const pub = accCtx(OV, {...ADMIN_ME, entry: "public"}, "#/hosts/scm/srv/srv-e");
    const pubDrwE = run(pub, '(() => { POP = {k: "menu:srv-more", id: "srv-e"}; const s = srvDrawer("srv-e"); POP = null; return s; })()');
    ok(!pubDrwE.includes("解除故障待修"));
    run(C, 'D.hosts[0] = {...D.hosts[0], platform_fault: D.fleet.servers.find(x => x.id === "srv-e").platform_fault, error: "连不上", health: {state: "down"}}');
    ok(run(C, 'hostState(D.hosts[0]).label === platformFaultLabel() && !alertsOf(D.hosts[0]).some(a => a.msg.includes("掉线"))'));
  });

  // #72：换人登记了新的一台、旧的从列表去掉后，开着旧那台的抽屉跟到新的那台（地址原地换掉），不停在“已经没有这一台”
  t("overview", "换人后抽屉跟到新的那台", () => {
    run(O, `SAVED = [D, OPS, history.replaceState]; history.replaceState = (s, t, h) => { location.hash = h; };
      D = {...D, fleet: {...D.fleet, servers: D.fleet.servers.filter(s => s.id !== "srv-d")}};
      OPS = {t: D.generated + 1, op: {kind: "swap", person: "PERSON4", active: true, ids: ["srv-d"], t0: D.generated, steps: [{name: "登录", state: "ok"}], conn: {sid: "srv-e", holder: "PERSON4", cmd: "ssh -p 1 x"}}}`);
    const h = page(O, "#/hosts/scm/srv/srv-d");
    ok(O.location.hash === "#/hosts/scm/srv/srv-e", "抽屉没跟到新的那台：" + O.location.hash);
    ok(!h.includes("组内服务器里已经没有这一台"), "换人后抽屉停在“已经没有这一台”");
    has(h, "换人（→ PERSON4）进行中", "新的那台抽屉里接着给进度");
    run(O, 'OPS = {...OPS, op: {...OPS.op, conn: null}}');            // 不知道换到了哪台：照旧说一句
    has(page(O, "#/hosts/scm/srv/srv-d"), "组内服务器里已经没有这一台"); ok(O.location.hash === "#/hosts/scm/srv/srv-d");
    run(O, 'OPS = {...OPS, op: {...OPS.op, ids: ["srv-x"], conn: {sid: "srv-e", holder: "PERSON4", cmd: "ssh -p 1 x"}}}');   // 别的操作的 conn：不把无关的抽屉带走
    has(page(O, "#/hosts/scm/srv/srv-d"), "组内服务器里已经没有这一台"); ok(O.location.hash === "#/hosts/scm/srv/srv-d", "op.ids 不含这一台也跳走了：" + O.location.hash);
    run(O, "[D, OPS, history.replaceState] = SAVED");
  });
  t("overview", "short：去掉括号、超过 5 个字截成 4 个加省略号", () => { ok(run(O, 'short("abcdefg")') === "abcd…"); ok(run(O, 'short("主机（A6000）")') === "主机"); });
  t("overview", "组内服务器页：指标、各状态的卡片、未识别进程；人员与共享盘选项卡", () => {
    const h = page(O, "#/hosts/scm");
    has(h, "3 / 4 卡（2 台）", "专用池"); has(h, "4 / 2 卡", "公用池"); has(h, "超过全组上限"); has(h, "未识别的 GPU 进程"); has(h, "宿主机 PID 777");
    has(h, "专用池已占 3 / 4 卡（2 台）", "专用池分组按卡数与台数展示");
    has(h, "还能开 1 卡；端口自动挑", "专用池剩 1 卡（min(4-3, 2)）");
    has(h, "PERSON4 的作业在平台上找不到", "核对的提醒"); has(h, "掉线");
    const p = page(O, "#/people"); has(p, "NEWBIE"); has(page(O, "#/people/NEWBIE"), "下个月来");
    const d = page(O, "#/disk"); has(d, "OWNER"); has(d, "stray_dir");
  });
  t("overview", "共享盘公共资源行标记、独立柔和色、抽屉目录拆出与 diskBar 图例一致（#912）", () => {
    const C = ovCtx(OV, RR);
    ok(run(C, 'DKC("公共")') === "var(--pub)", "公共行应使用独立语义色 var(--pub)");
    ok(run(C, 'DKC("stray_dir")') === "var(--muted)", "未认领目录应继续使用灰色 var(--muted)");
    has(ovHtml, "--pub:", "overview.html 应定义 --pub 语义色变量");
    has(ovHtml, ".b-pub {", "overview.html 应定义 .b-pub 徽章样式");
    ok(!ovHtml.includes("var(--border)"), "overview.html 不应引入未定义的 var(--border)");
    const dh = page(C, "#/disk");
    clean(dh, "#912 共享盘页");
    // 联动树表与宽表：公共行使用 var(--pub) 标识色，树表不重复贴「公共资源」徽章，宽表保留徽章与一级目录副文案
    has(dh, 'background:var(--pub)', "共享盘页应为公共行与 diskBar 使用 var(--pub)");
    ok(!dh.includes('>公共资源</b><span class="badge b-pub'), "树表「公共资源」行不应紧挨着重复贴「公共资源」徽章");
    run(C, 'STG_TM_VIEW = "table";');
    const dhTbl = page(C, "#/disk");
    clean(dhTbl, "#912 共享盘宽表");
    has(dhTbl, 'class="badge b-pub nw"', "宽表公共行应带轻量 .b-pub 徽章");
    has(dhTbl, ">公共资源</span>", "宽表公共行徽章文案应为公共资源");
    has(dhTbl, 'class="sm mut dk-pub-dirs"', "宽表公共行应展示包含的一级目录副文案");
    has(dhTbl, ".vscode-server/、datasets/、envs/、labmon/", "副文案应展示公共包含的一级目录");
    has(tips(dhTbl), "公共归属与系统目录：.vscode-server/、datasets/、envs/、labmon/、weights/", "悬停提示应展示公共目录明细");
    // 未认领目录仍显示灰色圆点与「目录」字样
    ok(/background:var\(--muted\)[\s\S]*?<b>stray_dir<\/b>\s*<span class="sm mut nw"[^>]*>目录<\/span>/.test(dhTbl), "未认领目录应保持灰色与目录标记");
    run(C, 'STG_TM_VIEW = "split";');
    // diskBar 中公共色块与下方图例一致使用 var(--pub)
    const barHtml = run(C, "diskBar(D.disk)");
    ok(/style="[^"]*background:var\(--pub\)[^"]*"[^>]*>公共</.test(barHtml) || /background:var\(--pub\)[\s\S]*?公共/.test(barHtml), "diskBar 色块应包含公共与 var(--pub)");
    ok(/<i class="dot\s*" style="background:var\(--pub\)"><\/i>公共 /.test(barHtml), "diskBar 图例应与色块一致使用 var(--pub)");
    // 点开公共行抽屉：默认只读展示目录名与占用，右上角「管理归属与提醒线」点击展开归属调整下拉框（含「默认（公共）」与「单独列出」）
    const pdClosed = drw(C, "#/disk-drw/%40shared/%E5%85%AC%E5%85%B1");
    clean(pdClosed, "#912 公共抽屉（默认只读态）");
    has(pdClosed, 'data-dkmanage="1"', "公共抽屉应提供「管理归属与提醒线」切换按钮");
    ok(!pdClosed.includes('data-dkown='), "默认只读态不应直接铺开归属下拉框");
    for (const u of ["weights/llama-8b", "datasets/imagenet", "envs/pt24", "labmon/hosts"]) {
      has(pdClosed, u.replace("/", "/<wbr>"), "公共抽屉应列出子目录 " + u);
    }
    run(C, 'FDK.manage = true; POP = {k: "menu:fm:dkown:weights", id: ""}; render(false)');
    const pd = el(C, "drwp").innerHTML;
    clean(pd, "#912 公共抽屉（展开管理态）");
    ok(!pd.includes("<select"), "共享盘目录归属统一复用 filterMenu，不得使用原生 <select>");
    has(pd, 'data-dkown="weights"', "公共抽屉展开管理后应为 weights 提供归属调整菜单");
    has(pd, 'data-fmopt="dkown:weights" data-fmval=""', "默认公共目录缺省选项应存在");
    has(pd, ">默认（公共）<", "默认公共目录缺省选项应标明默认（公共）");
    has(pd, 'data-fmopt="dkown:weights" data-fmval="weights"', "默认公共目录应提供单独拆出选项");
    has(pd, ">单独列出（weights/）<", "默认公共目录应显示单独列出文案");
    // 回归 #912 预审 F1：前端不硬编码 DEFAULT_PUBLIC_DIRS，严格消费后端 K.public_dirs
    const S1 = JSON.parse(JSON.stringify(OV));
    S1.disk.public_dirs = ["custom_pub"];
    S1.disk.owners.find(o => o.public).dirs = ["custom_pub", "weights", "."];
    S1.disk.owners_set = {weights: "LEGACY_GROUP"};
    const C1 = ovCtx(S1, RR);
    drw(C1, "#/disk-drw/%40shared/%E5%85%AC%E5%85%B1");
    run(C1, 'FDK.manage = true; POP = {k: "menu:fm:dkown:custom_pub", id: ""}; render(false)');
    const pd1 = el(C1, "drwp").innerHTML;
    clean(pd1, "#912 公共抽屉自定义 public_dirs 与覆盖态");
    has(pd1, 'data-fmenu="dkown:custom_pub" aria-haspopup="listbox" aria-expanded="true" aria-controls="fm-dkown_custom_pub-panel" aria-label="custom_pub/ 归给谁" data-dkown="custom_pub"', "custom_pub 使用 filterMenu");
    has(pd1, 'data-fmopt="dkown:custom_pub" data-fmval=""', "仅后端 K.public_dirs 中的目录显示默认（公共）");
    has(pd1, ">默认（公共）<", "仅后端 K.public_dirs 中的目录显示默认（公共）文案");
    has(pd1, 'data-fmopt="dkown:custom_pub" data-fmval="custom_pub"', "仅后端 K.public_dirs 中的目录显示单独列出");
    has(pd1, ">单独列出（custom_pub/）<", "仅后端 K.public_dirs 中的目录显示单独列出文案");
    run(C1, 'POP = {k: "menu:fm:dkown:weights", id: ""}; render(false)');
    const pd1w = el(C1, "drwp").innerHTML;
    has(pd1w, 'data-fmopt="dkown:weights" data-fmval=""', "不在 K.public_dirs 中的 weights 缺省项存在");
    has(pd1w, ">按名字（缺省）<", "不在 K.public_dirs 中的 weights 不得被前端硬编码误判为默认公共目录");
    // 回归 #912 预审 F3：抽屉右上角目录副文案统一复用 diskDirName，遇到根目录 "." 显示「根目录文件」而非 "./"
    has(pd1, "根目录文件", "抽屉目录副文案应将 . 渲染为根目录文件");
    ok(!pd1.includes("./"), "抽屉目录副文案不应裸露 ./");
    // 回归 #912 预审 F2：默认公共目录被覆写为非名单自定义名时，保留已选项且不丢单独列出选项
    const S2 = JSON.parse(JSON.stringify(OV));
    S2.disk.owners_set = {weights: "LEGACY_GROUP"};
    const C2 = ovCtx(S2, RR);
    drw(C2, "#/disk-drw/%40shared/%E5%85%AC%E5%85%B1");
    run(C2, 'FDK.manage = true; POP = {k: "menu:fm:dkown:weights", id: ""}; render(false)');
    const pd2 = el(C2, "drwp").innerHTML;
    has(pd2, 'data-fmopt="dkown:weights" data-fmval="weights"', "默认公共目录被覆写为非名单名时仍保留单独列出选项");
    has(pd2, 'aria-selected="true" data-fmopt="dkown:weights" data-fmval="LEGACY_GROUP"', "默认公共目录被覆写为非名单名时保留已选覆盖项");
    // 自定义 worker_home 目录名与 XSS 防护验证
    const SX = JSON.parse(JSON.stringify(OV));
    SX.disk.public_dirs = ["datasets", "envs", "labmon", "weights", BAD];
    SX.disk.owners.find(o => o.public).dirs = ["weights", BAD];
    const CX = ovCtx(SX, RR);
    clean(page(CX, "#/disk"), "#912 共享盘页目录名 XSS");
    clean(drw(CX, "#/disk-drw/%40shared/%E5%85%AC%E5%85%B1"), "#912 公共抽屉目录名 XSS");
  });
  ta("overview", "普通用户共享盘：公共资源独立柔和色分段、其他已用扣减、只读板块且无系统杂项与管理入口（#938）", async () => {
    const SU = JSON.parse(JSON.stringify(OVU));
    const G = 2 ** 30;
    SU.disk.df = {total: 1000 * G, used: 500 * G, free: 500 * G};
    SU.disk.owners = [
      {name: "OWNER", person: true, public: false, dirs: ["owner"], b: 120 * G, n: 20, m: NOW - 600, cold: 10 * G, d24: 5 * G, d7: 12 * G, t0: NOW - 300, pending: 0, units: [{u: "owner/proj", b: 120 * G, n: 20, m: NOW - 600, cold: 10 * G, d24: 5 * G, d7: 12 * G, t: NOW - 300, top: []}]},
      {name: "公共", person: false, public: true, dirs: ["datasets", "labmon", "weights"], b: 80 * G, n: 50, m: NOW - 1200, cold: 30 * G, d24: 2 * G, d7: 6 * G, t0: NOW - 300, pending: 0, limit: null, over: false, units: [
        {u: "datasets/coco", b: 50 * G, n: 30, m: NOW - 1200, cold: 20 * G, d24: 2 * G, d7: 6 * G, t: NOW - 300, top: [["train.tar", 40 * G]]},
        {u: "weights/m1", b: 25 * G, n: 15, m: NOW - 1200, cold: 10 * G, d24: 0, d7: 0, t: NOW - 300, top: []},
        {u: "labmon", b: 5 * G, n: 5, m: NOW - 1200, cold: 0, d24: 0, d7: 0, t: NOW - 300, top: []},
      ]},
    ];
    const pubRows = [
      {node_id: "np1", name: "coco", kind: "resource", category: "datasets", relative_path: "datasets/coco", path: "$LABMON_PUBLIC/datasets/coco", domain_id: "@shared", b: 50 * G, n: 30, m: NOW - 1200, cold: 20 * G, d24: 2 * G, d7: 6 * G, t: NOW - 300, active_refs: 0, recent_refs: 0, ref_projects: [], ref_users: [], coverage_note: "仅统计显式引用", cleanup: null},
      {node_id: "np2", name: "m1", kind: "resource", category: "weights", relative_path: "weights/m1", path: "$LABMON_PUBLIC/weights/m1", domain_id: "@shared", b: 25 * G, n: 15, m: NOW - 1200, cold: 10 * G, d24: 0, d7: 0, t: NOW - 300, active_refs: 0, recent_refs: 0, ref_projects: [], ref_users: [], coverage_note: "仅统计显式引用", cleanup: null},
    ];
    const mkUserCtx = snap => {
      const q = [];
      const w = mkCtx(ovSrc, snap, {hash: "#/disk", filename: "overview.js", me: OWNER_ME, fetch: u => {
        const s = String(u);
        const body = s.includes("api/disk/public")
          ? {rc: 0, data: {domains: snap.disk.domains || [], policy: "协作读写", coverage_note: "仅统计显式引用", partial: false, resources: pubRows, total: 2, offset: 0, remaining_count: 0}}
          : s.includes("api/disk/tree")
            ? {domain_id: "@shared", node: {node_id: "r", name: "全盘", kind: "root", b: 75 * G}, children: [{node_id: "pub", name: "公共资源", kind: "public", b: 75 * G, has_children: true}], total: 1, offset: 0, remaining_count: 0}
            : {};
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => body});
      }});
      w.setTimeout = fn => { q.push(fn); return q.length; };
      return {w, flush: async () => { for (let i = 0; i < 3; i++) { while (q.length) q.shift()(); await new Promise(r => setTimeout(r, 0)); } }};
    };
    const u1 = mkUserCtx(SU);
    page(u1.w, "#/disk");
    await u1.flush();
    const dh = page(u1.w, "#/disk");
    clean(dh, "#938 普通用户共享盘页");
    has(dh, 'background:var(--pub)', "进度条与图例应使用 var(--pub)");
    has(dh, "公共资源 80.0 GiB", "图例应展示公共资源体积");
    has(dh, "其他已用 300 GiB", "匿名其他已用应扣减本人与公共（500 - 120 - 80 = 300）");
    has(dh, 'data-stg-pub="1"', "应渲染独立公共资源分区画廊");
    ok(!dh.includes('data-fold="diskPublic"'), "不应再渲染旧版折叠公共资源卡");
    has(dh, 'data-stg-pub-sec="datasets"', "应渲染数据集独立分区");
    has(dh, "datasets/coco", "公共资源画廊应包含数据集");
    ok(!dh.includes('data-fold="diskMisc"') && !dh.includes("<code>labmon</code>"), "普通用户不应接收或展示系统杂项节点");
    ok(!/data-dkown|id="dklim"|data-fop=|data-stg-clean=|复制引用/.test(dh), "普通用户公共资源区块严禁出现管理写入口或复制引用按钮");
    // 仅公共无本人目录时，绝不把 owners[0] 误当本人
    const SNoMe = JSON.parse(JSON.stringify(SU));
    SNoMe.disk.owners = [SNoMe.disk.owners[1]];
    const u0 = mkUserCtx(SNoMe);
    page(u0.w, "#/disk");
    await u0.flush();
    const dh0 = page(u0.w, "#/disk");
    clean(dh0, "#938 无本人目录仅公共");
    has(dh0, "名下暂无目录", "仅公共时本人 KPI 应显示名下暂无目录");
    has(dh0, "公共资源 80.0 GiB", "仅公共时进度条仍展示公共资源分段");
    has(dh0, "其他已用 420 GiB", "仅公共时其他已用扣减公共（500 - 80 = 420）");
    ok(!dh0.includes("<b>本人目录</b>"), "仅公共时不应把公共渲染成本人目录卡片");
    has(dh0, "共享盘上暂无", "仅公共时应渲染无本人目录空态卡");
  });
  // #632：关机即删掉登记，页面上不再有“已关机”的卡、收起折叠与按 id 的「开机」；要用只在池里「+ 开新的」
  t("overview", "关机删登记：没有已关机的卡与收起，开机只剩「+ 开新的」，关机确认说清删登记（#632）", () => {
    const O = ovCtx(OV, RR);
    ok(run(O, "canOps()") === true, "离线预览里应能看到平台操作");
    ok(run(O, 'typeof offHidden === "undefined" && typeof OFF_FULL_TIP === "undefined"'), "#591 的收起判定还在");
    ok(run(O, "D.fleet.servers.every(x => !('off' in x))"), "快照里组内服务器还带 off");
    const h = page(O, "#/hosts/scm");
    ok(!h.includes("已收起") && !h.includes("fleetoff:") && !h.includes("pg-off"), "卡片墙还有收起已关机的折叠");
    ok(!h.includes("已关机"), "卡片墙还有“已关机”");
    ok(!/data-kind="open" data-id=/.test(h), "卡片上还有按 id 的「开机」");
    has(h, 'data-kind="open" data-pool="pool-private"', "专用池没满时应有「+ 开新的」");
    ok(!/data-kind="open" data-pool="pool-public"/.test(h), "公用池已满（3/2）不该有「+ 开新的」");
    const gp = run(O, 'givePicker("NEWBIE")');
    ok(!/data-kind="open" data-id=/.test(gp), "分配一台里还有按 id 的「开机」");
    has(gp, 'data-kind="open" data-pool="pool-private"', "分配一台里应有专用池的开新的");
    const dr = page(O, "#/hosts/scm/srv/srv-b");
    ok(!/data-kind="open" data-id=/.test(dr), "抽屉里还有「开机」");
    has(tips(run(O, '(() => { POP = {k: "menu:srv-more", id: "srv-h"}; const s = srvBtns(D.fleet.servers.find(x => x.id === "srv-h")); POP = null; return s; })()')), "并从清单删掉这台的登记", "关机按钮的提示没说删登记");
    const ask = run(O, '(() => { const P0 = POP; POP = {k: "off", id: "srv-h", ack: false}; const r = offAsk(D.fleet.servers.find(x => x.id === "srv-h")); POP = P0; return r; })()');
    has(ask, "停掉作业，这台从清单删掉"); has(ask, "要用就在这个池点「开新的」");
    ok(run(O, "rpList().length") === run(O, "D.fleet.servers.length + D.fleet.mine.length"), "续租抽屉应列出全部登记着的");
    has(ovSrc, 'if (k.startsWith("rec:")) render(false);', "展开折叠的重画只剩记录卡");
  });
  t("overview", "人员页（#15）：头像分得清人、卡上没有无字图标、账号与服务器分两行标、提醒在人员选项卡收成一行、设置浮窗够宽", () => {
    const O = ovCtx(OV, RR);
    const ab = run(O, '["PERSON3", "PERSON4", "PERSON12", "OWNER", "alice-2", "ab_cd", "张三丰", ""].map(pabbr).join(",")');
    ok(ab === "P3,P4,P12,OW,A2,AC,张三,?", "缩写：" + ab);
    const p = page(O, "#/people");
    has(p, ">P3</span>"); has(p, ">P4</span>"); ok(!p.includes(">PER</span>"), "人员卡头像还是 PER");
    has(p, 'style="--pc:', "共享盘上有配色的人，头像沿用那份配色");
    const grid = p.slice(p.indexOf("people-grid"));
    ok(!/class="ib"|data-place="card"/.test(grid), "人员卡上还有没文字的图标按钮");
    has(grid, '<span class="pk sm">服务器</span>'); has(grid, '<span class="pk">看板账号</span>');
    has(p, ">修改默认设置</button>", "默认设置是带文字的按钮");
    has(page(O, "#/people/OWNER"), "分配一台</button>", "分配一台在人员抽屉里");
    // 提醒：平台服务器选项卡完整显示、指标条在；人员页收成一行可展开不放指标条；共享盘页独立无平台提醒条（#775）
    const sv = page(O, "#/hosts/scm"); has(sv, '<div class="fsum usum">'); has(sv, '<div class="alerts"><div>⚠');
    const ph = page(O, "#/people"); ok(!ph.includes('<div class="fsum'), "#/people 还有指标条");
    ok(/<details class="alerts fold fleet-al" data-fold="fleetal" ><summary>[\s\S]*?⚠ 组内 \d+ 条提醒/.test(ph), "#/people 的提醒没收成一行");
    const dh = page(O, "#/disk"); ok(!dh.includes('<div class="fsum'), "#/disk 还有指标条"); has(dh, "data-storage-card");
    // 独立共享盘页（#/disk）必须完整保留 notify: true 与 notify: false 两类告警，与侧栏告警角标一致（#775 复审回归）
    has(dh, "共享盘：OWNER 24 小时涨了 40 GiB", "管理员共享盘页必须显示 notify:true 的暴涨告警");
    has(dh, "ME 超过提醒线 100 GiB", "管理员共享盘页必须同时保留 notify:false 的提醒线告警");
    const dkBadge = run(O, 'navModel(route()).top.find(x => x.k === "disk").bad');
    ok(dkBadge === 1, "共享盘侧栏角标应计入 notify:true 告警：" + dkBadge);
    // 统一主机页（#/hosts）顶部提醒条与侧栏「主机」角标口径一致：无重复自用机，但展示平台服务器非重复告警并链向 #/hosts/scm
    const ha = page(O, "#/hosts");
    has(ha, '<a href="#/hosts/scm">平台服务器</a>', "#/hosts 应展示平台服务器告警并链向平台选项卡");
    run(O, 'const G0 = ST.get; ST.get = (k, d) => k === "cardOpen" ? {fleetal: true} : G0(k, d)');
    has(page(O, "#/people"), 'data-fold="fleetal" open>', "展开后重画又收起");
    has(ovHtml, ".pop:has(> .pform) { width: min(560px", "人员设置浮窗的宽度");
  });
  t("overview", "人员卡按当前管理员显示我（#70）", () => {
    const O = ovCtx(OV, RR);
    run(O, 'ME = {...ME, fleet_person: "ME"}');
    has(page(O, "#/people"), '>ME</b><span class="chip">我</span>');
    run(O, 'ME = {...ME, fleet_person: "PERSON3"}');
    has(page(O, "#/people"), '>PERSON3</b><span class="chip">我</span>');
    ok(!page(O, "#/people").includes('>ME</b><span class="chip">我</span>'));
  });

  t("overview", "人员卡（#52）：借卡的用量算给借的人，主人那边记“借出”；自用主机也有占比条与逐小时条", () => {
    const p = page(O, "#/people");
    ok(!p.includes("看主机页") && !p.includes("自用主机的用量"), "自用主机不再特殊化");
    const card = n => { const i = p.indexOf(`aria-label="${n} 的详情"`); const j = p.indexOf('class="fc pc', i); return p.slice(i, j < 0 ? undefined : j); };
    const me = card("ME"), ow = card("OWNER");
    has(me, "实验 88%"); has(me, "+1 台"); has(page(O, "#/people/ME"), "借 OWNER · 15105"); has(me, "借 OWNER 的 15105 16 小时");
    has(ow, "借出 16 小时（35%）"); has(ow, "借给 ME 16 小时（15105）"); ok(!ow.includes("实验时利用率"), "借出不算进主人的利用率");
    has(page(O, "#/hosts/scm"), "fc-hs", "卡片墙"); ok((page(O, "#/hosts/scm").match(/class="fc-hs"/g) || []).length === 7, "自用主机的卡也有逐小时条（关机的那台没有）");
    const sa = page(O, "#/hosts/scm/srv/srv-a"); has(sa, "近 7 天"); has(sa, "近 30 天");
    has(run(O, 'hourStrip(D.fleet.servers[0], true)'), "借给 ME");
    const hsCard = run(O, 'hourStrip(D.fleet.servers[0], false)');
    has(hsCard, '<svg class="hs-svg" viewBox="0 0 168 10" preserveAspectRatio="none"', "#519 卡片态 hourStrip 应输出合并段 SVG");
    ok(!hsCard.includes("<i ") && (hsCard.match(/<rect /g) || []).length < 40, "#519 卡片态 hourStrip 应大幅压缩 DOM 节点数：" + (hsCard.match(/<rect /g) || []).length);
    const ph = run(O, `perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 20, lent: 0}, util_job: 90}], total: {...D.fleet.holders.find(h => h.holder === "ME")},
      servers: [{id: "srv-b", from: "OWNER", first: ${NOW - 86400}, last: ${NOW}, hours: 16, frac: {job: 1}, util_job: 95}, {id: "srv-a", first: ${NOW - 86400}, last: ${NOW}, hours: 46, frac: {job: 0.9}, util_job: 90}]}})`);
    has(ph, "借 OWNER 的"); has(ph, "借来 / 借出"); clean(ph, "人员抽屉的近 30 天");
    const po = run(O, `perHist({d: {name: "OWNER", days: [{t: ${NOW - 86400}, h: {keepalive: 8, lent: 16}, util_job: null}], total: {...D.fleet.holders.find(h => h.holder === "OWNER")},
      servers: [{id: "srv-b", first: ${NOW - 86400}, last: ${NOW}, hours: 24, frac: {job: 0, lent: 0.66}, util_job: null, lent: 16, lent_to: [{id: "srv-b", to: "ME", h: 16}]}]}})`);
    has(po, "借出 16 小时"); has(po, "借出</span>", "图例"); clean(po, "主人的近 30 天");
    // #716：人员页与人员抽屉标注三套按人用量口径；公共固定机在 perHist 中标注「公共固定机」并链向主机页，不误标「已不在清单里」
    has(p, 'data-help="usage_scopes"', "人员页应挂三套用量口径问号提示");
    has(page(O, "#/people/ME"), 'data-help="usage_scopes"', "人员抽屉近 30 天应挂三套用量口径问号提示");
    const pubHist = run(O, `(() => {
      const prev = D.hosts.slice();
      D.hosts.push({id: "pub-4090", label: "公共 4090", standalone: true, host_kind: "public"});
      const html = perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 6}, util_job: 85}], total: {n: 6, hours: 6, frac: {job: 1}, h: {job: 6}, util_job: 85},
        servers: [{id: "pub-4090", first: ${NOW - 86400}, last: ${NOW}, hours: 6, frac: {job: 1}, util_job: 85}]}});
      D.hosts = prev;
      return html;
    })()`);
    has(pubHist, "公共固定机", "在用公共固定机应标注「公共固定机」");
    has(pubHist, 'data-drw="#/host-drw/pub-4090"', "公共固定机行应支持点击就地展开主机抽屉（保留 DSTACK）");
    ok(!pubHist.includes("已不在清单里"), "在用公共固定机不应误标「已不在清单里」");
    clean(pubHist, "公共固定机人员近 30 天明细");
  });
  t("overview", "取消预备与恢复放行分别提交，保护标识来自点下的按钮", () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    run(C, `calls = []; fetch = async (url, opt) => {
      calls.push([url, opt.method, JSON.parse(opt.body)]);
      return {ok: false, status: 409, json: async () => ({error: "请刷新"})};
    }`);
    for (const width of [1440, 375]) {
      C.innerWidth = width;
      for (const [state, action] of [["ready", "cancel"], ["held", "release"]]) {
        run(C, `D = {...D, hosts: D.hosts.map(h => h.id === "srv-a" ? {...h, auto_res: null, renew: {state: "${state}", t: 123.456}} : h)}`);
        for (const route of ["#/host/srv-a", "#/hosts/scm/srv/srv-a"]) {
          const html = page(C, route);
          const btn = html.match(/<button[^>]*data-renew="[^"]+"[^>]*data-host="srv-a"[^>]*>/)?.[0] || "";
          const dataset = Object.fromEntries([...btn.matchAll(/data-(\w+)="([^"]*)"/g)].map(m => [m[1], m[2]]));
          ok(dataset.renew === action, route + " " + state + " 按钮动作不符：" + btn);
          clickOn(C, "[data-renew]", dataset, "button");
          const req = run(C, "calls.pop()");
          ok(req?.[0] === "renew/srv-a/" + action && req[1] === "POST", "续租请求路径或方法不符");
          ok(JSON.stringify(req[2]) === (action === "release" ? '{"t":123.456}' : "{}"), "恢复放行须带对应的保护标识");
        }
      }
    }
  });
  // 自用主机的抽屉与组内服务器同一套（#58）：节一一对应（借用换成 worker），概况的行同名；按钮按这台能做什么给，续租是主机页那一组（renewBtns）
  t("overview", "自用主机抽屉（#58）：与组内服务器同一套模板；按钮按能力给；三处小问题", () => {
    const secs = h => [...h.matchAll(/<section class="card"[^>]*><div class="chd wrap"><b>([^<]*)<\/b>/g)].map(m => m[1]);
    const keys = h => { const i = h.indexOf("<b>概况</b>"), j = h.indexOf("</section>", i); return [...h.slice(i, j).matchAll(/<div class="kv">([\s\S]*?)<\/div>/g)]
      .flatMap(m => [...m[1].matchAll(/<span>([^<]*)<\/span><span>/g)].map(x => x[1])); };     // kvHtml：<span>键</span><span>值…
    const sa = page(O, "#/hosts/scm/srv/srv-a"), sd = page(O, "#/hosts/scm/srv/srv-d");
    ok(JSON.stringify(secs(sa)) === JSON.stringify(["概况", "worker", "现在", "在跑什么", "本地盘", "近 7 天", "开机参数", "事件"]), "自用主机的节：" + JSON.stringify(secs(sa)));
    ok(JSON.stringify(secs(sd).filter(s => s !== "借用")) === JSON.stringify(secs(sa).filter(s => s !== "worker")), "与组内服务器的节对不上：" + JSON.stringify(secs(sd)));
    // 「算力池」（入池，#24）：自用主机也能入池（#79），两边同一行
    ok(JSON.stringify(keys(sa)) === JSON.stringify(keys(sd)), `概况的行不一样：${JSON.stringify(keys(sa))} / ${JSON.stringify(keys(sd))}`);
    has(sa, "保活由 worker 停启"); ok(!sa.includes("资源曲线、续租与开保活在主机页"), "旧的那句还在");
    for (const b of ["预备续租", "续租"]) has(sa, `${b}</button>`, "自用主机的一级按钮：");
    const saBtns = run(O, '(() => { POP = {k: "menu:srv-more", id: "srv-a"}; const s = srvBtns(srvById("srv-a")); POP = null; return s; })()');
    for (const b of ["换人", "关机"]) has(saBtns, b, "自用主机的更多菜单：");
    for (const b of ["立即探测", "开保活", "这是保活", "借来用"]) ok(!saBtns.includes(`>${b}<`), "自用主机不该有：" + b);
    has(sd, "立即探测", "组内服务器照旧能立即探测");
    for (const l of ["利用率", "显存", "CPU", "内存", "本地盘"]) has(text(sa.slice(sa.indexOf("<b>现在</b>"))), l, "现在：");
    has(tips(sa), "含保活", "内存悬停：worker 状态里没有保活进程树单独的量");
    has(sa, "alpha_train_s1"); has(sa, "labmon 之外：jupyter"); has(sa, 'href="#/host/srv-a"', "worker 节链到主机页");
    ok(!/<b>worker<\/b>[\s\S]*?hold_until_data[\s\S]*?<\/section>/.test(sa.slice(0, sa.indexOf("<b>现在</b>"))), "worker 节的在跑不列占位任务");
    has(sa, "registry.local/lab/ubuntu:me", "开机参数");
    clean(sa, "自用主机抽屉");
    // 人员抽屉里的那一行与抽屉标题同一句池类型（fKind）：以前写成“自用 srv-a 专用”
    const pm = page(O, "#/people/ME"), r0 = pm.indexOf('class="drow" data-drw="#/hosts/scm/srv/srv-a"'), row = pm.slice(r0, pm.indexOf("</div>", r0));
    ok(r0 >= 0, "人员抽屉里没有 srv-a 那一行"); has(row, "自用"); ok(!row.includes("专用"), "人员抽屉把自用主机写成专用：" + row);
    ok(run(O, "D.fleet.servers.concat(D.fleet.mine).map(fKind).join()") === "公用,公用,公用,专用,公用,公用,自用");
    // 掉线的自用主机：红点、提醒条有它（以前 fleetAlerts 只看组内服务器）；租期快到的也提醒
    const dn = run(O, `(() => { const m = D.fleet.mine[0], o = {...m}; Object.assign(m, {state: "down", down: "连不上", since: ${NOW - 600}, sample: null, lease_end: ${NOW + 3 * H}});
      const r = [fDot(m), fleetAlerts().filter(a => a.startsWith("ME（srv-a）")), fleetDue().map(x => x.id)]; Object.assign(m, o); return r; })()`);
    ok(dn[0] === "var(--bad)", "掉线的自用主机该是红点：" + dn[0]);
    ok(dn[1].some(a => a.includes("掉线")) && dn[1].some(a => a.includes("续租")), "提醒条该有自用主机的掉线与租期：" + JSON.stringify(dn[1]));
    ok(dn[2].includes("srv-a"), "租期快到的自用主机也进批量续租的缺省勾选");
    // 卡片：显存同一个口径（去掉保活），利用率取样本；worker 状态过期（没有样本）时写“—”，不拿旧数
    const fw = page(O, "#/hosts/scm"), ca = fw.slice(fw.indexOf('id="fc-srv-a"'), fw.indexOf('id="fc-', fw.indexOf('id="fc-srv-a"') + 5));
    has(ca, "显存（去掉保活）"); ok(!fw.includes("显存（实验）"));
    ok(run(O, "fUtil({...D.fleet.mine[0], sample: null}).v") === null, "没有样本时利用率该是空");
    // 首页只列一次（审查 B1）：自用主机的掉线、租期快到由主机自己的告警（alertsOf）报，组内提醒不再重复；「告警」指标卡同一口径
    const hm = run(O, `(() => { const m = D.fleet.mine[0], h = D.hosts.find(e => e.id === "srv-a"), om = {...m}, oh = {...h};
      Object.assign(m, {state: "down", down: "连不上", since: ${NOW - 600}, lease_end: ${NOW + 3 * H}});
      Object.assign(h, {health: {...h.health, state: "down", since: ${NOW - 600}, why: "连不上"}, lease_end: ${NOW + 3 * H}});
      location.hash = "#/"; render(true); const v = document.getElementById("view").innerHTML;
      const alStart = v.indexOf('id="home-alerts"');
      const al = v.slice(alStart, v.indexOf('<section class="home-mod"', alStart));
      const n = (allAlerts().length + fleetAlerts(false).length + projAlerts().length), kpi = v.match(/data-hkpi="alerts"[\\s\\S]*?<div class="v"[^>]*>(\\d+)/)[1];
      const r = [al, n, +kpi, fleetAlerts().filter(a => a.startsWith("ME（srv-a）")).length]; Object.assign(m, om); Object.assign(h, oh); return r; })()`);
    const rows = hm[0].split("⚠").filter(a => a.includes("srv-a"));
    ok(rows.filter(a => a.includes("租期")).length === 1, "首页 srv-a 的租期该只列一条：" + JSON.stringify(rows));
    ok(rows.filter(a => a.includes("掉线")).length === 1, "首页 srv-a 的掉线该只列一条：" + JSON.stringify(rows));
    ok(hm[2] === hm[1], `「告警」指标卡多算了：${hm[2]} / ${hm[1]}`);
    ok(hm[3] === 2, "组内页、侧栏、抽屉的提醒照旧带自用主机：" + hm[3]);
    // 本机不在内网时 worker 节先写错误，不拿旧时钟写“在写状态 N 秒前”（审查 N1）
    const lo = run(O, `(() => { const m = D.fleet.mine[0], h = D.hosts.find(e => e.id === "srv-a"), om = {...m}, oh = {...h};
      Object.assign(h, {lan_off: true}); Object.assign(m, {error: "本机不在内网"}); const r = workerSec(m); Object.assign(m, om); Object.assign(h, oh); return r; })()`);
    has(lo, "本机不在内网"); ok(!lo.includes("在写状态"), "不在内网时还写在写状态：" + lo);
    has(run(O, "workerSec(D.fleet.mine[0])"), "在写状态");
    // 有任务时续租是红框、确认要勾「可以中断」，没勾时确认键禁用（审查 N3；renewBtns / goRenew 共用，抽屉里守着）
    const rn = run(O, `(() => { const m = D.fleet.mine[0], os = m.state; m.state = "job"; const b = srvBtns(m); POP = {k: "renew", id: m.id, ack: false};
      const pop = srvBtns(m); POP.ack = true; const ok2 = srvBtns(m); m.state = "keepalive"; POP = null; const lw = m.lw; m.lw = null; const ka = srvBtns(m); m.lw = lw; m.state = os;
      return [b, pop, ok2, ka]; })()`);
    has(rn[0], 'class="btn danger" data-fop="renewone"', "有任务时续租该是红框");
    has(rn[1], "确认可以中断"); ok(/data-fop="renew1"[^>]*disabled/.test(rn[1]), "没勾确认时「中断并续租」该禁用");
    ok(!/data-fop="renew1"[^>]*disabled/.test(rn[2]), "勾了确认后该能点");
    ok(!rn[3].includes('class="btn danger" data-fop="renewone"'), "只有保活（本地盘也没写多少）时续租不该是红框");
  });
  t("overview", "fleetAlerts / guardText / gdIcon", () => {
    const al = run(O, "fleetAlerts()"); ok(al.some(a => a.includes("PERSON3")), "srv-d 20 小时内到期该提醒：" + JSON.stringify(al)); ok(!leak(al.join("\n")));
    const g = run(O, "D.fleet.servers.map(guardText)"); has(g[1], `（${run(O, `tsHM(${NOW - H})`)} 开）`); has(g[0], "借来在用"); has(g[2], "没开成：ssh 失败"); has(g[4], "没开守护"); has(run(O, "guardText({...D.fleet.servers[4], guard: null})"), "掉线或还没探到");
    const manual = run(O, `guardText({...D.fleet.servers[2], guard: {on: true, status: "fail", fail: {msg: "保活持续空转，请核对脚本"}}})`);
    ok(manual === "保活持续空转，请核对脚本", manual);
    ok(!leak(g.join("\n")), JSON.stringify(g));
    ok(!leak(run(O, "D.fleet.servers.map(gdIcon).join('')")));
  });
  t("overview", "人员抽屉：共享盘默认只读目录胶囊，展开「管理归属与提醒线」后显示输入框并保留未保存值", () => {
    let h0 = run(O, 'FDK = {}; diskOwner("ME")');
    has(h0, 'data-dkmanage="1"'); ok(!h0.includes('id="dklim"'), "默认只读态不展开提醒线输入框");
    has(h0, "提醒线 100 GiB", "默认只读态摘要应保留已设提醒线");
    run(O, 'FDK = {manage: true}');
    let h = run(O, 'diskOwner("ME")'); has(h, 'id="dklim"'); has(h, 'value="100"');
    run(O, 'FDK.limit = "12"'); h = run(O, 'diskOwner("ME")'); has(h, 'value="12"');
    ok(run(O, 'FIN.dklim[0] === "K" && finOf(FIN.dklim) === FDK'), "dklim 的值没记在 FDK");
    run(O, "FDK = {}");
    has(run(O, 'diskOwner("NOBODY")'), "存储中暂无归到 NOBODY 的目录");
  });
  t("overview", "共享盘的两张表（#108）：长目录名折行、不把「统计于」挤出去；窄屏目录名独占一行、按人只留五列", () => {
    const long = "me/codex-remote-batch/snapshots/run_20261107_seed0_lr3e4_bs256_warmup2000_long";
    const h = run(O, 'diskOwner("ME")');
    has(h, '<table class="dku">'); has(h, `<code>${long.replaceAll("/", "/<wbr>")}</code>`, "目录名在 / 处可折行");
    has(tips(h), long + "\nstep_120000.ckpt", "悬停第一行是全名");
    has(tips(h), "me/archives\nbig.tar", "原来的最大几项照样在");
    const css = ovHtml.replace(/\s+/g, " ");
    has(css, ".dku code { overflow-wrap: anywhere; }"); has(css, ".dkp td:first-child b { overflow-wrap: anywhere; }");
    const narrow = css.slice(css.indexOf("@media (max-width: 600px)"));
    has(narrow, ".dku:not(.lwt):not(.wdt):not(.storage-bktbl) tr:not(:first-child) { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "窄屏 3 列带标签网格行");
    has(narrow, ".dku.storage-bktbl tr:not(:first-child) { display: grid; grid-template-columns: minmax(0, 1fr) auto;", "Drive 分布表窄屏专用 2 列网格");
    has(narrow, ".dkp tr.link { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "按人表窄屏 3 列带标签网格行");
    run(O, 'STG_TM_VIEW = "table";');
    const d = page(O, "#/disk"), hd = d.slice(d.indexOf('<table class="dkp">'));
    run(O, 'STG_TM_VIEW = "split";');
    ok(hd.length > 20, "宽表视图按人表没有 dkp");
    for (const c of ["近 30 天", "文件数", "最近修改"]) has(hd, `hide-sm">${c}</th>`, "窄屏收起 " + c);
    has(hd, 'hide-sm" aria-sort=', "7 天列应在窄屏收起并支持排序");
    has(hd, 'data-dksort="b"', "占用列应支持表头排序");
    has(hd, 'data-dksort="d24"', "24 小时列应支持表头排序");
    has(hd, 'data-dksort="d7"', "7 天列应支持表头排序");
    has(hd, 'data-dksort="cold"', "90 天没改列应支持表头排序");
    has(hd, '<th class="r">统计于</th>', "窄屏留着 统计于");
    ok(!/<td class="nw"><i class="dot"/.test(hd), "按人表第一列不该 nowrap：长目录名会把右边几列挤出去");
    // #179：只剩已删除单位、没有现存单位（t0 为空且 pending 为 0）的行不出现在「按人」表里，不出现「还没扫（0 个」
    ok(!hd.includes("EXPORT_GONE"), "只剩已删除单位的行不该出现在按人表里");
    ok(!hd.includes("还没扫（0 个"), "不该出现自相矛盾的「还没扫（0 个」");
    has(hd, "stray_dir", "仍有待扫目录的行照常显示");
    has(hd, "还没扫（3 个目录排着）", "pending > 0 时照常写还没扫");
    ok(run(O, 'personDiskLine("EXPORT_GONE")') === "", "人员卡不该把只剩已删除单位的行写成待扫描");
  });
  t("overview", "共享盘增长的关注档（#108）：7 天内占满或暴涨告警「暴涨」，30 天内「在涨」，不只靠颜色、不借告警红", () => {
    const G = 2 ** 30, free = run(O, "D.disk.df.free"), lv = x => run(O, `diskHeat(${JSON.stringify(x)})?.lv ?? null`);
    ok(lv({d24: free / 3, d7: 0}) === "hi", "3 天占满");
    ok(lv({d24: free / 20, d7: 0}) === "mid", "20 天占满");
    ok(lv({d24: 0, d7: 7 * free / 20}) === "mid", "近 7 天的速度也算");
    ok(lv({d24: free / 60, d7: free / 60}) === null, "60 天才占满不标");
    ok(lv({d24: -5 * G, d7: -5 * G}) === null, "在减少不标");
    ok(run(O, `diskHeat({d24: 0, d7: 0}, true)?.lv`) === "hi", "暴涨告警在就是高");
    run(O, "SAVED = D.disk.df.free; D.disk.df.free = 2 ** 39");                 // 剩 512 GiB：每天不到 1 GiB 的不算在涨
    ok(lv({d24: 0.9 * G, d7: 0}) === null, "每天不到 1 GiB 不标");
    run(O, "D.disk.df.free = SAVED");
    const h = run(O, `diskHeat({d24: ${free / 3}, d7: 0})`);
    has(h.why, "约 3 天占满剩余"); has(h.why, "照近 24 小时的速度");
    ok(run(O, `diskHeat({d24: ${2 * G}, d7: 0}, false, {df: {free: ${4 * G}}})?.lv`) === "hi", "显式传入域对象 K 时按该域剩余容量计算");
    ok(run(O, `diskHeat({d24: ${2 * G}, d7: 0}, false, {df: {free: ${900 * G}}})`) === null, "显式传入大余量域 K 时不误报");
    const dSplit = page(O, "#/disk");
    has(dSplit, "heat-hi", "默认联动树表 OWNER 暴涨行应标高");
    has(dSplit, "⇈暴涨</span>", "默认联动树表带暴涨文字与箭头");
    run(O, 'STG_TM_VIEW = "table";');
    const d = page(O, "#/disk"), hd = d.slice(d.indexOf('<table class="dkp">'));
    run(O, 'STG_TM_VIEW = "split";');
    const own = hd.slice(hd.indexOf('data-drw="#/disk-drw/%40shared/OWNER"') - 110); ok(own.slice(0, 110).includes("heat-hi"), "OWNER 有暴涨告警：行标高");
    has(own, '⇈暴涨</span>', "带文字与箭头"); has(own, '<span class="heat-n hi">+6.5</span>', "24 小时数字同色加粗");
    ok(!hd.includes("color:var(--bad)\">+"), "增量不再用告警红");
    const people = page(O, "#/people");
    has(people, "⇈暴涨</span> · 共享盘", "人员卡把增长标记放在共享盘读数前");
    const css = ovHtml.replace(/\s+/g, " ");
    ok(/--heat: #[0-9a-f]{6}/.test(css) && !/--heat: var\(--(bad|warn|ok|accent)\)/.test(css), "关注档有自己的颜色");
  });
  t("overview", "afterText / occItems / hostTags / hostShort / noWorkBadge", () => {
    ok(run(O, 'afterText([["proj-b", "x"], ["proj-a", "y"]], "proj-a")') === "proj-b 的 x、y");
    ok(run(O, 'afterText([["proj-a", "a"], ["proj-a", "b"], ["proj-a", "c"], ["proj-a", "d"], ["proj-a", "e"], ["proj-a", "f"]], "proj-a")') === "a、b、c 等 6 个前置");
    ok(run(O, "hostShort(D.hosts[1])") === "借 OWNER" && run(O, "hostShort(D.hosts[0])") === "srv-a");
    const b = run(O, "hostTags(D.hosts[1], {now: D.generated})"); clean(b, "hostTags"); has(b, "OWNER");
    const nw = run(O, `noWorkBadge(${NOW - 86400})`); has(nw, run(O, "noWorkLabel()")); has(nw, run(O, `ts(${NOW - 86400})`));
    ok(run(O, "noWorkBadge(null)") === "");
    const wg = run(O, `waitGoneBadge(${NOW - 1800}, false)`); has(wg, run(O, "waitGoneLabel()")); has(wg, "b-mute");
    ok(run(O, `waitGoneBadge(${NOW - 1800}, true)`) === "" && run(O, "waitGoneBadge(null, false)") === "");
  });
  ta("overview", "保活守护时间：草稿有效且有变化才可点保存或按回车，不合法时当场写范围", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm/auto");
    run(C, `D.fleet.interval = 635; render(true);
      POSTS = []; fleetPost = async (kind, body) => { POSTS.push([kind, body]); throw new Error("测试保存失败"); };
      SAVE = {disabled: true, toggleAttribute(k, on) { if (k === "disabled") this.disabled = on; }};
      HINT = {hidden: true, textContent: ""};
      oldQuery = document.querySelector.bind(document);
      document.querySelector = q => q === "[data-acsave]" ? SAVE : q === "[data-gdhint]" ? HINT : oldQuery(q);`);
    const enter = (isComposing = false) => fire(C, "keydown", {id: "gdidle"}, {key: "Enter", isComposing});
    const input = (id, value, disabled) => {
      fire(C, "input", {id, value});
      ok(run(C, "SAVE.disabled") === disabled, id + " 输入 " + value + " 的保存状态不符");
    };
    for (const v of ["", "3", "30.5", "1441", "060"]) { input("gdidle", v, true); enter(); }
    ok(run(C, "POSTS.length") === 0, "无效或等价草稿被回车提交");
    ok(run(C, "HINT.hidden && document.getElementById('gdidle').attrs['aria-invalid'] === 'false'"), "等价草稿也出了范围提示");
    // 不合法：范围提示当场出现（只列不合法的那项），回车把焦点留在那个框里（#26）
    input("gdidle", "1441", true);
    ok(run(C, "!HINT.hidden && HINT.textContent === '空闲多久开填 10 到 1440 的整数分钟'"), "不合法时没有范围提示：" + run(C, "HINT.textContent"));
    ok(run(C, "document.getElementById('gdidle').attrs['aria-invalid'] === 'true'"), "不合法的框没标 aria-invalid");
    run(C, `FOCUSED = null; document.getElementById("gdidle").focus = () => { FOCUSED = "gdidle"; }`);
    enter();
    ok(run(C, "FOCUSED === 'gdidle' && POSTS.length === 0"), "回车没把焦点留在不合法的框");
    has(run(C, "autoOpsDrawer()"), "空闲多久开填 10 到 1440 的整数分钟</div>", "重画后范围提示没了");
    has(run(C, "autoOpsDrawer()"), 'min="10" max="1440"');
    input("gdidle", "30", false); input("gdwatch", "61", true); input("gdwatch", "5", false);
    focusText(C, 'id: "gdidle",');
    run(C, "fops().guard.idle_min = 30; render(false)");
    ok(run(C, "SAVE.disabled && BL === 0"), "刷新后保存状态未更新或打断了输入");
    input("gdwatch", "0", false); enter(true);
    ok(run(C, "POSTS.length") === 0, "输入法选词触发了保存");
    enter();
    ok(run(C, "POSTS.length === 1 && GDDRAFT.busy && POSTS[0][0] === 'guard' && POSTS[0][1].idle_min === 30 && POSTS[0][1].watch_min === 0"), "有效草稿没有按整数提交");
    enter(); await Promise.resolve();
    ok(run(C, "POSTS.length === 1 && !GDDRAFT.busy && GDDRAFT.err === '测试保存失败'"), "重复提交或丢了失败提示");
    has(run(C, "autoOpsDrawer()"), 'value="0"', "保存失败后丢草稿");
  });
  ta("overview", "待恢复入口独立于操作回执，点击只请求该机的 ka", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/host/srv-a"), sent = [];
    run(C, `pollOps = () => {};
      D.fleet.ops = {...fops(), op: {}, boot: {"srv-a": {needs_ka: true}, "srv-b": {needs_ka: true}}};
      HKA = D.hosts.find(h => h.id === "srv-a");`);
    const card = () => run(C, "renewCard(HKA)");
    has(card(), "待恢复");
    has(card(), "继续恢复");
    has(run(C, 'srvBtns(srvById("srv-a"))'), 'data-fop="ka"');
    ok(!run(C, 'srvBtns(srvById("srv-b"))').includes('data-fop="ka"'), "借用中不能手动开保活");
    run(C, 'D.fleet.ops.op = {kind: "renew", ids: ["srv-d"], steps: [], error: "失败"}');
    const btn = card().match(/data-fop="(ka)" data-id="([^"]+)"/);
    ok(btn && btn[2] === "srv-a", "操作结果覆盖后恢复目标有误");
    run(C, 'D.fleet.ops.op.active = true');
    ok(!/data-fop="ka"[^>]*>/.test(card()) || /data-fop="ka"[^>]*disabled/.test(card()), "在途操作时不可重复提交");
    run(C, 'D.fleet.ops.op.active = false');
    C.fetch = async (url, opts) => {
      sent.push([url, opts.method, JSON.parse(opts.body)]);
      return {ok: true, json: async () => ({})};
    };
    clickOn(C, "[data-fop]", {fop: btn[1], id: btn[2]}, "button");
    await Promise.resolve();
    ok(JSON.stringify(sent) === '[["fleet/op/ka","POST",{"ids":["srv-a"]}]]', "恢复请求有误：" + JSON.stringify(sent));
  });
  t("overview", "异名升格机待恢复时按平台编号操作，批量续租和普通启动不绕过善后", () => {
    const C = accCtx(OV, ADMIN_ME, "#/host/resident");
    run(C, `HKA = D.hosts.find(h => h.id === "srv-a");
      Object.assign(HKA, {id: "resident", worker_up: false, platform: {fleet_id: "srv-d"}});
      Object.assign(srvById("srv-d"), {promoted: true, host_id: "resident"});
      D.fleet.ops = {...fops(), op: null, boot: {"srv-d": {needs_ka: true}}};`);
    for (const width of [375, 1440]) {
      C.innerWidth = width;
      const body = page(C, "#/host/resident");
      has(body, 'data-fop="ka" data-id="srv-d"');
      ok((body.match(/data-fop="ka"/g) || []).length === 1, "主机页出现了重复的恢复按钮");
      ok(!body.includes('data-wstart="resident"'), "普通启动绕过了续租保护");
    }
    has(run(C, 'srvBtns(srvById("srv-d"))'), 'data-fop="ka" data-id="srv-d"');
    ok(/data-rsel="srv-d"\s+disabled/.test(run(C, 'renewDrawer("srv-d")')), "待恢复机仍可勾选");
    ok(!run(C, "rpBody(RPICK).ids.length"), "待恢复机仍会被批量续租");
    run(C, 'D.fleet.ops.op = {kind: "ka", ids: ["srv-d"], active: true, steps: [], t0: D.generated}');
    ok(!run(C, "renewCard(HKA)").includes('data-fop="ka"'), "恢复中不应重复操作");
    run(C, "D.fleet.ops.op = null; ME.ops = false");
    ok(!run(C, "renewCard(HKA)").includes('data-fop="ka"'), "无平台操作权限不应显示按钮");
    run(C, 'ME.ops = true; D.fleet.ops.boot["srv-d"].needs_ka = false');
    ok(!run(C, "renewCard(HKA)"), "恢复完成后仍显示待恢复卡片");
  });
  ta("overview", "批量续租与与平台核对（#917）：未登录时直接发起操作，零 captcha 请求与零验证码弹窗", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm/renew/srv-d");
    run(C, `render(true); OPS = {...fops(), session: {logged_in: false, state: "none"}}; RPICK.ack.add("srv-d");
      CALLS = []; fleetPost = async (k, b) => { CALLS.push([k, b]); return {...fops(), op: {kind: k, active: false, t0: D.generated, ids: b?.ids || [], steps: [{name: "登录", state: "ok", note: "自动登录 u"}]}}; }; pollOps = () => {};`);
    await run(C, 'fopAct("renewgo")');
    ok(run(C, 'CALLS.length === 1 && CALLS[0][0] === "renew" && CALLS[0][1].ids.join() === "srv-d"'), "未登录点续租应直接 POST renew，不得先拉 captcha");
    const hRen = drw(C, "#/hosts/scm/renew/srv-d");
    ok(!hRen.includes("fcapin") && !hRen.includes("cap-code") && !hRen.includes("验证码"), "续租抽屉不得再出现验证码输入");
    drw(C, "#/hosts/scm/srv/srv-e");
    ok(run(C, "RPICK") === null, "切到服务器抽屉后应清理续租勾选");

    const A = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    page(A, "#/hosts/scm");
    run(A, `D.fleet.ops = {...D.fleet.ops, session: {logged_in: false, state: "none"}};
      SYNC_CALLS = []; fleetPost = async (k, b) => { SYNC_CALLS.push([k, b]); return {...fops(), op: {kind: "sync", active: false, t0: D.generated, steps: [{name: "登录", state: "ok", note: "自动登录 u"}]}}; }; pollOps = () => {};`);
    await run(A, 'fopAct("sync")');
    ok(run(A, 'SYNC_CALLS.length === 1 && SYNC_CALLS[0][0] === "sync"'), "未登录点与平台核对应直接 POST sync");
    const hSync = page(A, "#/hosts/scm");
    ok(!hSync.includes("fcapin") && !hSync.includes("cap-code"), "与平台核对不得弹出验证码框");
    // 出错时在原按钮旁展示错误
    run(A, 'fleetPost = async () => { throw new Error("网络异常"); }');
    await run(A, 'fopAct("sync")');
    has(page(A, "#/hosts/scm"), "网络异常");
  });
  /* ---------- 旧借用型算力池 UI 已彻底移除（#212 PR 1） ---------- */
  t("overview", "旧借用型算力池 UI 已移除（#212）：组内页、服务器抽屉、主机页、我的账号与侧栏不再出现入池/收回/旧池抽屉", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm"); clean(fl, "组内页");
    for (const bad of ['data-drw="#/fleet/pool"', "台入池", "没有服务器入池", ">入池</span>"]) {
      ok(!fl.includes(bad), "组内页残留旧池 UI：" + bad);
    }
    ok(!run(C, "morePanel(route())").includes("#/fleet/pool"), "「更多」里不该再有旧算力池子项");
    for (const id of ["srv-a", "srv-g", "srv-h"]) {
      const dr = page(C, "#/hosts/scm/srv/" + id); clean(dr, "抽屉 " + id);
      ok(!dr.includes('data-lend=') && !dr.includes("入池设置") && !dr.includes("算力池借着"), `${id} 抽屉残留旧入池/收回 UI`);
    }
    const hp = page(C, "#/host/srv-a"); clean(hp, "主机页");
    ok(!hp.includes('data-lend=') && !hp.includes("入池设置"), "自用主机页残留旧入池 UI");
    // 直接访问已删除的 #/fleet/pool 安全降级，不报错也不打开抽屉
    page(C, "#/fleet/pool"); ok(!run(C, "DKEY"), "访问已删除的 #/fleet/pool 不该打开抽屉");
    // 我的账号页不再渲染旧入池「我的服务器」
    const U = accCtx(OVU, OWNER_ME, "#/me"); run(U, "ACC.at.me = 1");
    const m = page(U, "#/me"); clean(m, "我的账号");
    ok(!m.includes("我的服务器") && !m.includes("入池设置"), "我的账号页残留旧入池节");
  });
  t("overview", "选规格与同池换节点（#172）：多规格池分组显示各规格空位、换节点按钮按池规格显隐、开机/换人/换节点向导选规格与空位拦截、进度条新连接命令", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm");
    has(fl, "各规格空：nodeA-1GPU 2/4 · nodeB-1GPU 0/4");
    has(fl, "平台上这种规格空 2 / 4");
    // 多规格池（pool-public）显示可用「换节点」按钮；单规格池（pool-private）不显示；未核对过规格时置灰提示先核对
    const bd = run(C, '(() => { POP = {k: "menu:srv-more", id: "srv-d"}; const s = srvBtns(srvById("srv-d")); POP = null; return s; })()');
    has(bd, 'data-kind="move"'); ok(!/data-kind="move"[^>]*disabled/.test(bd), "多规格池的换节点按钮不该灰着");
    ok(!run(C, '(() => { POP = {k: "menu:srv-more", id: "srv-a"}; const s = srvBtns(srvById("srv-a")); POP = null; return s; })()').includes('data-kind="move"'), "单规格池不该显示换节点");
    const bNoSpecsFull = run(C, '(() => { const p = D.fleet.ops.pools["pool-public"], old = p.specs; p.specs = []; POP = {k: "menu:srv-more", id: "srv-d"}; const h = srvBtns(srvById("srv-d")); POP = null; p.specs = old; return h; })()');
    has(bNoSpecsFull, 'data-kind="move"'); ok(/data-kind="move"[^>]*disabled/.test(bNoSpecsFull), "暂无可用规格时换节点该置灰");
    has(tips(bNoSpecsFull), "暂无可用规格（可能已满）");
    const bNoSpecsNever = run(C, '(() => { const o = D.fleet.ops, p = o.pools["pool-public"], old = p.specs, oldT = o.pools_t; p.specs = []; o.pools_t = null; POP = {k: "menu:srv-more", id: "srv-d"}; const h = srvBtns(srvById("srv-d")); POP = null; p.specs = old; o.pools_t = oldT; return h; })()');
    has(tips(bNoSpecsNever), "先点「与平台核对」或在「池余量」里点「刷新余量」");
    // 服务器抽屉开机参数显示规格
    has(run(C, 'srvDrawer("srv-d")'), "<span>规格</span><span>nodeA-1GPU</span>");
    // 换人向导：同时列选人与各规格空位，缺省原规格，改选无空位规格时标错禁用
    const pvBad = {kind: "swap", pool: "pool-public", person: "PERSON5", job: "PERSON5", name: "PERSON5", spec: "s2b", orig_spec: "s2a", spec_name: "nodeB-1GPU",
      port: "15003", image: "registry.local/lab/ubuntu:base", image_src: "这人的设置", run_cmd: "sleep infinity", nodes: ["root@192.0.2.9", "root@192.0.2.10"],
      specs: OV.fleet.ops.pools["pool-public"].specs,
      items: [{code: "job", item: "作业名", ok: true, note: "PERSON5"}, {code: "port", item: "端口", ok: true, note: "15003（沿用原端口）"}, {code: "image", item: "镜像", ok: true, note: "img"},
        {code: "quota", item: "配额", ok: true, note: "公用池开完 2 台"}, {code: "spec", item: "规格", ok: false, note: "nodeB-1GPU，上次核对时空 0 / 4"}]};
    const sw = run(C, `FWIZ = {kind: "swap", sid: "srv-d", pool: "pool-public", person: "PERSON5", spec: "s2b", ack: true, newp: "", adv: true, pv: ${JSON.stringify(pvBad)}}; wizForm()`);
    has(sw, 'data-ws="s2a"'); has(sw, 'data-ws="s2b"'); has(sw, "原规格 · 空 2/4"); has(sw, "空 0/4");
    has(sw, "规格不对，改好才能开始"); has(sw, "<span>规格</span><span>nodeB-1GPU</span>");
    ok(/data-fop="wizgo" disabled/.test(sw), "无空位规格不该允许提交");
    // 换节点向导：无选人区、当前规格禁用标「当前」、未选目标规格提示先选、带本地盘风险确认、换节点标题与进度条
    const mv0 = run(C, 'FWIZ = {kind: "move", sid: "srv-d", pool: "pool-public", person: "PERSON3", spec: null, ack: false, newp: "", adv: false, pv: {orig_spec: "s2a", specs: D.fleet.ops.pools["pool-public"].specs, items: [{code: "spec", item: "规格", ok: false, note: "要选目标规格"}]}}; wizForm()');
    has(mv0, "换到哪个节点（规格）？"); ok(!mv0.includes('data-wp='), "换节点不该出现选人按钮");
    ok(/data-ws="s2a" disabled/.test(mv0), "换节点里当前规格必须禁用"); has(mv0, "当前 · 空 2/4");
    has(mv0, "先选一个目标规格"); has(mv0, "换节点会清空"); has(mv0, "已和 PERSON3 说好，本地盘可以清空");
    has(run(C, 'opStrip(fPanel(), DH.srv("srv-d"))'), "换节点向导开着");
    // 换节点完成进度条：显示新规格与新连接命令
    const prog = run(C, 'opProgress({kind: "move", t0: D.generated - 60, active: false, error: null, ids: ["srv-d"], spec: "s2b", spec_name: "nodeB-1GPU", steps: [{name: "登录", state: "ok", note: "u"}], conn: {sid: "10-15003", holder: "PERSON3", cmd: "ssh -p 15003 root@192.0.2.10", spec: "nodeB-1GPU", mine: false}})');
    has(prog, "换节点（→ nodeB-1GPU）完成"); has(prog, "ssh -p 15003 root@192.0.2.10");
    run(C, "FWIZ = null");
  });
  t("overview", "资源池实时余量弹窗（#328）：操作栏入口、各池规格与满池提示、未登录不触发验证码、刷新同步更新状态", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm");
    has(fl, 'id="fleet-more"');
    const flMore = run(C, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()');
    has(flMore, 'id="fleet-pools"');
    has(flMore, "池余量");
    // 打开弹窗：展示所有池与规格余量、不可排队/排队数与满池空规格提示
    const popOpen = run(C, `(() => {
      D.fleet.ops.pools["pool-full"] = {private: false, specs: []};
      D.fleet.ops.pools["pool-public"].specs[1].isSchedule = "0";
      D.fleet.ops.session = {logged_in: true, state: "ok"};
      POP = {k: "pools", id: "", route: "#/hosts/scm", trigger: "fleet-more"};
      return scmMoreMenu();
    })()`);
    has(popOpen, "pool-public");
    has(popOpen, "pool-full");
    has(popOpen, "空 2 / 4");
    has(popOpen, "不可排队");
    has(popOpen, "暂无可用（可能已满）");
    has(popOpen, 'data-fop="pools-refresh"');
    ok(!/data-fop="pools-refresh"[^>]*disabled/.test(popOpen), "已登录时刷新余量按钮应可点");
    // 未登录态：允许点刷新（后端按需自动无感登录），不再出现补登提示
    const popNoSess = run(C, 'D.fleet.ops.session = {logged_in: false, state: "none"}; scmMoreMenu()');
    has(popNoSess, "自动无感登录并刷新");
    ok(!/data-fop="pools-refresh"[^>]*disabled/.test(popNoSess), "未登录时刷新按钮应可点击按需无感登录");
    // 熔断态：展示熔断原因提示，且可点刷新尝试单次重连
    const popTrip = run(C, 'D.fleet.ops.session = {logged_in: false, state: "none", tripped: true, tripped_why: "密码错误<img src=x>"}; scmMoreMenu()');
    has(popTrip, "平台自动续登已暂停");
    ok(!popTrip.includes("<img src=x>"), "熔断原因必须 XSS 转义");
    // syncPoolsState 同步更新 OPS 与 D.fleet.ops
    const synced = run(C, 'syncPoolsState({t: 1794000999, pools: {"pool-x": {known: false, private: true, specs: [{specificationId: "sx", specificationName: "gpu-x", quantityAvailable: 3, specificationAmount: 4}]}}, session: {logged_in: true, state: "ok"}}); JSON.stringify({t: fops().pools_t, n: Object.keys(fops().pools).length, sp: poolSpecs("pool-x")[0]?.quantityAvailable})');
    ok(synced === JSON.stringify({t: 1794000999, n: 1, sp: 3}), `syncPoolsState 结果不符：${synced}`);
    // known: false 的陌生池出现在池余量浮窗中，但绝不污染卡片墙 fPools() / hostsPage()
    const fpNames = run(C, 'JSON.stringify(fPools().map(x => x[0]))');
    ok(!JSON.parse(fpNames).includes("pool-x"), `known:false 池不应进入卡片墙 fPools：${fpNames}`);
    has(run(C, "scmMoreMenu()"), "pool-x");
    ok(!run(C, "POP = null; hostsPage()").includes("pool-x"), "known:false 池不应在卡片墙渲染空分组");
  });
  ta("overview", "refreshPools（#328）：正确解析 postJSON Response（成功同步状态、HTTP 409/403 报错且不误报成功）", async () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    // 1) 成功分支：Response.json() 解析并同步 OPS / D.fleet.ops
    await run(C, `(() => {
      POP = {k: "pools", id: "", route: "#/hosts/scm", trigger: "fleet-pools"};
      fetch = async (u, o) => {
        if (u !== "fleet/pools/refresh" || o.method !== "POST") throw new Error("unexpected " + u);
        return {ok: true, status: 200, json: async () => ({
          t: 1794001234, cached: false, stale: false, note: null,
          pools: {"pool-refreshed": {known: false, private: false, specs: [{specificationId: "sr", specificationName: "gpu-r", quantityAvailable: 5, specificationAmount: 8}]}},
          session: {logged_in: true, state: "ok"}
        })};
      };
      return refreshPools();
    })()`);
    ok(run(C, 'fops().pools_t') === 1794001234, "refreshPools 未更新 pools_t");
    ok(run(C, 'poolSpecs("pool-refreshed")[0]?.quantityAvailable') === 5, "refreshPools 未更新 pools.specs");
    ok(run(C, 'POP.note') === "已从平台刷新最新余量" && !run(C, 'POP.err'), "成功刷新提示不符");

    // 2) HTTP 409 报错分支：显示服务端 error，绝不误报成功
    await run(C, `(() => {
      fetch = async () => ({ok: false, status: 409, json: async () => ({error: "这台看板服务是备用"})});
      return refreshPools();
    })()`);
    ok(run(C, 'POP.err') === "这台看板服务是备用", "HTTP 409 错误未显示：" + run(C, 'POP.err'));
    ok(!run(C, 'POP.note'), "HTTP 409 不应设置成功 note");
  });
  ta("overview", "kamark 二次确认（#396）：点「这是保活」弹出 popConfirm 展示匹配关键字，确认后才 POST fleet/keepalive", async () => {
    const C = ovCtx(OV, RR, "#/hosts/scm/srv/srv-h"), sent = [];
    run(C, "probeNow = async () => {};");
    C.fetch = async (u, o) => {
      sent.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "fleet/op/keepalive") return {ok: true, status: 200, json: async () => ({ok: true})};
      return {ok: true, status: 200, json: async () => structuredClone(OV)};
    };
    const d0 = drw(C, "#/hosts/scm/srv/srv-h");
    has(d0, 'data-fop="kamark" data-id="srv-h" data-name="100"');
    ok(!d0.includes('data-fop="kamarkgo"'), "未点按钮前不应展开确认弹窗");
    // 点击「这是保活」只打开确认弹窗，不直接发 POST
    await run(C, 'fopAct("kamark", {ids: ["srv-h"], name: "100"})');
    ok(sent.length === 0, "点「这是保活」不应绕过二次确认直接 POST");
    const d1 = drw(C, "#/hosts/scm/srv/srv-h");
    has(d1, "将「train.py」标记为保活？");
    has(d1, "<code>/data/share/person7/exp/train.py</code>", "弹窗应明确展示要写入的匹配关键字");
    has(d1, 'data-fop="kamarkgo" data-id="srv-h" data-name="100"');
    // 点击「确认标记」后发 POST fleet/op/keepalive 并关闭弹窗
    await run(C, 'fopAct("kamarkgo", {ids: ["srv-h"], name: "100"})');
    ok(sent.some(([u, b]) => u === "fleet/op/keepalive" && b?.id === "srv-h" && b?.pid === 100), "确认后应 POST fleet/op/keepalive：" + JSON.stringify(sent));
    ok(run(C, "POP") === null, "提交成功后应关闭确认弹窗");
  });
  ta("overview", "共有型算力池管理员 GUI 新建/编辑/删除与公网/普通用户权限隔离（#240、#330）", async () => {
    const OPTS = {
      pools: [{id: "shared", host_id: "pool", label: "共有算力池", hosts: ["srv-a"], members: ["amy", "bob"], exclusive: false, worker_home: "/data/me/labmon", user_root_prefix: "/data/{user}", lists: 2},
              {id: "otherp", host_id: "pool:otherp", label: "另一个池", hosts: ["srv-busy"], members: ["bob"], exclusive: true, worker_home: "/data/me/labmon", user_root_prefix: null, lists: 0}],
      hosts: [
        {id: "srv-a", label: "srv-a（A6000）", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "shared", pool_label: "共有算力池", from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
        {id: "srv-c", label: "srv-c（同域空闲）", shared_root: "/data", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null, from_fleet: true, fleet_holder: "OWNER", can_demote: true, demote_why: ""},
        {id: "srv-busy", label: "srv-busy（他池）", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "otherp", pool_label: "另一个池", from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
        {id: "srv-diff", label: "srv-diff（异域）", shared_root: "/other", worker_home: "/data/other/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null, from_fleet: true, fleet_holder: "PERSON3", can_demote: false, demote_why: "主机上仍有 1 个在跑任务，暂不可撤回常驻"},
        {id: "srv-ind", label: "srv-ind（独立）", worker_home: "~/.local/work/labmon", returned: false, standalone: true, borrow: false, share_host: true, eligible: false, why: "独立主机不共享集群 worker_home，不可入池", pool_id: null, pool_label: null, from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
      ],
      fleet_servers: [
        {id: "srv-d", label: "srv-d", holder: "OWNER", pool: "pool-public", state: "monitor_only", status: "仅监控", why: "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）", can_manage: true, can_promote: true},
        {id: "srv-e", label: "srv-e", holder: "PERSON2", pool: "pool-public", state: "borrowed", status: "借用中", why: "借用中，不可入池（共有算力池仅支持常驻主机，与借卡解耦）", can_manage: false, can_promote: false},
      ],
      users: [{name: "amy", fleet_person: "OWNER"}, {name: "bob", fleet_person: "PERSON3"}],
      error: null,
    };
    // 1. 空池态：管理员侧栏始终显示「算力池」，打开 #/pool 显示空态与「+ 新建算力池」；非池成员普通用户严格隐藏
    const S0 = JSON.parse(JSON.stringify(OV)); S0.pool = null;
    const A0 = accCtx(S0, ADMIN_ME);
    page(A0, "#/pool");
    has(el(A0, "side").innerHTML, 'href="#/pool"', "管理员空池态侧栏必须常驻算力池入口");
    const p0 = [el(A0, "top").innerHTML, el(A0, "view").innerHTML].join("\n");
    clean(p0, "#240 管理员空池态");
    has(p0, "还没有配置共有型算力池"); has(p0, 'data-drw="#/pool/new"');
    const U0 = accCtx(S0, {...OWNER_ME, admin: false, pools: [], pool_member: false});
    page(U0, "#/");
    ok(!el(U0, "side").innerHTML.includes('href="#/pool"'), "非池成员普通用户侧栏不应显示算力池");
    page(U0, "#/pool/new");
    ok(!run(U0, "DKEY"), "普通用户不能打开算力池管理抽屉");

    // 2. 普通池成员：#/pool 无新建、无编辑按钮
    const UM = accCtx(OV, {...OWNER_ME, admin: false, pools: ["pool"], pool_member: true});
    const umHtml = page(UM, "#/pool");
    clean(umHtml, "#240 普通池成员视图");
    ok(!umHtml.includes("新建算力池") && !umHtml.includes('data-drw="#/pool/edit/'), "普通池成员不应出现新建或编辑按钮");

    // 3. 公网管理员（即便 ops=true）：新建与编辑按钮灰显并提示仅内网可改，抽屉只读不发请求
    const PUB = accCtx(OV, {...ADMIN_ME, entry: "public", ops: true});
    let pubFetched = false;
    PUB.fetch = () => { pubFetched = true; return Promise.resolve({ok: false, status: 404, json: async () => ({})}); };
    const pubHtml = page(PUB, "#/pool");
    clean(pubHtml, "#240 公网管理员算力池页");
    ok(/disabled[^>]*>\+ 新建算力池/.test(pubHtml), "公网管理员新建按钮必须灰显禁用");
    ok(/disabled[^>]*>.*编辑/.test(pubHtml), "公网管理员编辑按钮必须灰显禁用");
    has(tips(pubHtml), "仅内网入口可新建、编辑或删除算力池");
    const pubDrw = page(PUB, "#/pool/new");
    clean(pubDrw, "#240 公网管理员新建抽屉只读");
    ok(!pubFetched, "公网管理员打开抽屉不应请求 /api/pools/options");
    ok(!pubDrw.includes('data-pl="save"'), "公网管理员抽屉不应出现保存按钮");

    // 4. 内网管理员新建/编辑/删除全流程：无 <select>、2 项分段按钮、异域与他池主机标灰、popConfirm 删除
    const A = accCtx(OV, ADMIN_ME);
    run(A, `POSTED = []; collectNow = () => {};`);
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, json: async () => OPTS});
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({msg: "操作成功"})});
    };
    page(A, "#/pool/new");
    await new Promise(r => setTimeout(r, 0));
    const drwNew = el(A, "drwp").innerHTML;
    clean(drwNew, "#240 新建算力池抽屉");
    has(drwNew, "只在同一台物理机运行，不跨机拼卡");
    ok(!/<select\b/i.test(drwNew), "新建/编辑算力池抽屉绝不使用 <select>");
    has(drwNew, 'class="seg form-seg"');
    has(drwNew, 'role="radiogroup"'); has(drwNew, "独占模式"); has(drwNew, "开放模式");
    has(drwNew, '<footer class="dft">');
    has(drwNew, "已归属「另一个池」"); has(drwNew, "独立主机不共享集群 worker_home");
    has(drwNew, "管理员默认可用本池，显式设权（含 ×1）才计入公平份额"); has(drwNew, "全部普通用户");
    // #330 / #434 / #1234：通俗区分共享调度目录与成员项目目录范围，不向用户裸露 hosts.toml / worker_home / user_root_prefix 内部键名
    ok(!drwNew.includes("已锁定共享目录"), "不应再出现易混淆的「已锁定共享目录」文案");
    ok(!drwNew.includes("请先在 hosts.toml 登记为常驻") && !drwNew.includes("hosts.toml"), "算力池抽屉不应暴露 hosts.toml 文件名");
    has(drwNew, "共享调度目录"); has(drwNew, "成员项目目录范围"); has(drwNew, "{user}"); has(drwNew, "{person}"); has(drwNew, "{disk_dir}");
    has(drwNew, 'data-help="pool_edit"', "算力池抽屉应挂载 pool_edit 问号指引");
    has(drwNew, 'data-help="pool_mode"', "算力池抽屉提交模式应挂载 pool_mode 问号指引");
    const emptyPoolHtml = page(accCtx({...structuredClone(OV), pool: {pools: []}}, ADMIN_ME), "#/pool");
    ok(!emptyPoolHtml.includes('data-help="pool_mode"'), "算力池空态页标题旁不再错挂 pool_mode 问号");
    has(drwNew, 'data-help="pool_weight"', "算力池抽屉成员权重应挂载 pool_weight 问号指引");
    ok(/id="plurpwarn"[^>]*display:none/.test(drwNew), "#800：未选普通成员时不应显示多人池目录围栏提醒");
    has(drwNew, "可选常驻调度主机"); has(drwNew, 'class="dfold pl-fleet" data-plfold="fleet"'); has(drwNew, "<b>从组内服务器登记常驻（2 台）</b>");
    has(drwNew, 'class="dfold pl-adv" data-plfold="adv"', "优雅自动续租与目录围栏应默认折叠进高级设置");
    has(drwNew, "借用中，不可入池"); ok(!drwNew.includes("已关机"), "入池候选里不该再有已关机的组内服务器（#632）");
    has(drwNew, 'data-pl="promask" data-v="srv-d"');
    ok(!drwNew.includes('data-pl="promask" data-v="srv-e"'), "借用中组内服务器不应出现登记为常驻按钮");
    has(drwNew, 'data-dem="ask" data-id="srv-c" data-where="pool"', "源自组内且未入池空闲主机应出现撤回常驻按钮");
    has(tips(drwNew), "主机上仍有 1 个在跑任务，暂不可撤回常驻");
    has(drwNew, 'href="#/hosts/scm/srv/srv-d"'); has(drwNew, 'href="#/hosts/scm"');
    has(drwNew, "检测到多个共享调度目录不一致");
    // #434：测试「登记为常驻」二次确认勾选与提交后刷新 options，以及「撤回常驻」流程
    run(A, `poolAct("promask", {v: "srv-d"})`);
    const drwProm = el(A, "drwp").innerHTML;
    clean(drwProm, "#434 登记为常驻二次确认弹窗");
    has(drwProm, "已与持有人（OWNER）说好");
    ok(/data-pl="promgo"[^>]*disabled/.test(drwProm), "未勾选已与持有人说好时确认登记按钮应禁用");
    run(A, `poolInput({dataset: {plf: "promAck"}, checked: true}, "change")`);
    ok(!/data-pl="promgo"[^>]*disabled/.test(el(A, "drwp").innerHTML), "勾选确认后应可提交登记");
    await run(A, `poolAct("promgo", {v: "srv-d"})`);
    const promReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/promote')");
    ok(promReq && promReq[1]?.id === "srv-d" && promReq[1]?.confirmed === true, "登记载荷不对：" + JSON.stringify(promReq));
    run(A, `fleetDemoteAct("ask", {id: "srv-c", where: "pool"})`);
    const drwDem = el(A, "drwp").innerHTML;
    clean(drwDem, "#434 撤回常驻确认弹窗");
    has(drwDem, 'data-dem="go" data-id="srv-c" data-where="pool"');
    // #901 复审回归：poolLeave 清理 dem-pool 浮窗；再重新打开后执行提交
    ok(run(A, 'POP?.k === "dem-pool" && POP?.route === location.hash'), "poolDrawer 撤回浮窗应绑定 dem-pool 与当前路由");
    run(A, `const savedPM = PM; poolLeave(); PM = savedPM;`);
    ok(run(A, "POP") === null, "poolLeave 必须清理已打开的 dem-pool 确认浮窗");
    run(A, `fleetDemoteAct("ask", {id: "srv-c", where: "pool"})`);
    await run(A, `fleetDemoteAct("go", {id: "srv-c", where: "pool"})`);
    const demReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/demote')");
    ok(demReq && demReq[1]?.id === "srv-c", "撤回载荷不对：" + JSON.stringify(demReq));
    run(A, "POSTED = []");
    ok(run(A, 'PM.form.user_root_prefix') === "", "候选跨盘时不猜目录");
    run(A, 'poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change")');
    has(el(A, "drwp").innerHTML, 'data-plf="user_root_prefix" value="/data/{disk_dir}"', "按已选主机预填本人目录");
    run(A, 'poolInput({dataset: {plf: "host", v: "srv-c"}, checked: false}, "change")');
    ok(run(A, 'PM.form.user_root_prefix') === "", "取消选中后不沿用上一块盘");
    // 勾选 srv-c 后，异域 srv-diff 自动标灰并显示 worker_home 不同原因；测试 user_root_prefix 校验与保存
    run(A, `poolInput({dataset: {plf: "id"}, value: "gpu2"}, "change");
      poolInput({dataset: {plf: "label"}, value: "GPU 池 2"}, "change");
      poolInput({dataset: {plf: "user_root_prefix"}, value: "relative/path"}, "change");
      poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change");
      poolInput({dataset: {plf: "member", v: "amy"}, checked: true}, "change");
      poolAct("mode", {v: "0"});`);
    has(el(A, "drwp").innerHTML, "成员项目目录围栏须为绝对路径", "相对路径 user_root_prefix 应被前端校验拦截");
    // #800：多人池勾选普通成员且 user_root_prefix 留空时给出非阻断推荐提示，不禁用保存；填入合法路径后提示收起
    run(A, `poolInput({dataset: {plf: "user_root_prefix"}, value: ""}, "change");`);
    run(A, 'poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change")');
    ok(run(A, 'PM.form.user_root_prefix') === "", "保留管理员手动清空的模板");
    const blankUrp = el(A, "drwp").innerHTML;
    has(blankUrp, "推荐多人共享盘算力池配置", "选中普通成员且留空 user_root_prefix 时应展示推荐提示");
    ok(!/id="plurpwarn"[^>]*display:none/.test(blankUrp), "多人池留空时 plurpwarn 应可见");
    ok(!/data-pl="save"[^>]*disabled/.test(blankUrp), "留空 user_root_prefix 为推荐引导，不得阻断保存");
    run(A, `poolInput({dataset: {plf: "user_root_prefix"}, value: "/root/data1/{user}"}, "change");`);
    ok(/id="plurpwarn"[^>]*display:none/.test(el(A, "drwp").innerHTML), "填写 user_root_prefix 后推荐提示应收起");
    const afterPick = el(A, "drwp").innerHTML;
    clean(afterPick, "#240/#330 选机后异域主机标灰");
    ok(!afterPick.includes('data-pl="smode"') && !afterPick.includes("调度方式"), "#671 PR4a：池只用共享队列，抽屉没有调度方式开关");
    has(afterPick, "共享调度目录不同"); has(afterPick, "共享调度目录：");
    ok(!afterPick.includes("已锁定共享目录"), "选机后也不应出现「已锁定共享目录」");
    await run(A, `poolAct("save", {})`);
    const saved = run(A, "POSTED[0]");
    ok(saved && saved[0] === "api/pools/save" && saved[1].id === "gpu2" && saved[1].create === true && saved[1].exclusive === false
       && saved[1].hosts[0] === "srv-c" && saved[1].members[0] === "amy" && saved[1].user_root_prefix === "/root/data1/{user}",
       "保存载荷不对：" + JSON.stringify(saved));
    ok(!("shared" in saved[1]), "保存载荷不再带 shared");

    // 编辑态：ID 只读，删除走 popConfirm，有活跃清单时默认禁用确认、勾强制删除后提交 api/pools/remove
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    const drwEdit = el(A, "drwp").innerHTML;
    clean(drwEdit, "#240 编辑算力池抽屉");
    has(drwEdit, 'data-plf="user_root_prefix" value="/data/{user}"', "编辑时保留原模板");
    has(drwEdit, "只在同一台物理机运行，不跨机拼卡");
    ok(!/<select\b/i.test(drwEdit), "编辑抽屉也不使用 <select>");
    ok(/data-plf="id"[^>]*readonly/.test(drwEdit), "编辑态池 ID 必须只读");
    // 有未完成清单的池即使取消勾选原机，仍锁定原共享域防止误切到异域
    run(A, `poolInput({dataset: {plf: "host", v: "srv-a"}, checked: false}, "change")`);
    has(el(A, "drwp").innerHTML, "有未完成清单时不可切换", "有未完成清单的池清空勾选后仍应锁定原共享域");
    run(A, `poolInput({dataset: {plf: "host", v: "srv-a"}, checked: true}, "change")`);
    has(drwEdit, 'data-pl="delask"');
    run(A, `poolAct("delask", {})`);
    const drwDel = el(A, "drwp").innerHTML;
    clean(drwDel, "#240 删除二次确认弹窗");
    has(drwDel, "该算力池当前仍有 2 条没跑完的清单");
    ok(/data-pl="delgo"[^>]*disabled/.test(drwDel), "有活跃清单未勾强制删除时确认按钮应禁用");
    run(A, `poolInput({dataset: {plf: "forceDel"}, checked: true}, "change")`);
    ok(!/data-pl="delgo"[^>]*disabled/.test(el(A, "drwp").innerHTML), "勾选强制删除后确认按钮应可点");
    await run(A, `poolAct("delgo", {})`);
    const removed = run(A, "POSTED[1]");
    ok(run(A, 'PM === null && POP?.k !== "pl-del"'), "删池成功后应退出编辑并关闭确认浮层");
    ok(removed && removed[0] === "api/pools/remove" && removed[1].id === "shared" && removed[1].force === true, "删除载荷不对：" + JSON.stringify(removed));

    // 5. 恶意字符串在候选主机名、worker_home、成员名、user_root_prefix 与 fleet_servers 中全部转义
    const EVIL_OPTS = JSON.parse(JSON.stringify(OPTS));
    EVIL_OPTS.hosts[1].label = "机" + BAD;
    EVIL_OPTS.hosts[3].worker_home = "/d/" + BAD;
    EVIL_OPTS.users[0].fleet_person = "人" + BAD;
    EVIL_OPTS.fleet_servers[0].label = "组" + BAD;
    EVIL_OPTS.fleet_servers[0].holder = "持" + BAD;
    EVIL_OPTS.fleet_servers[0].why = "因" + BAD;
    const AE = accCtx(OVE, ADMIN_ME);
    AE.fetch = () => Promise.resolve({ok: true, json: async () => EVIL_OPTS});
    page(AE, "#/pool/new");
    await new Promise(r => setTimeout(r, 0));
    clean(el(AE, "drwp").innerHTML, "#240 恶意候选数据转义");
  });
  t("overview", "#319/#917 首页平台登录态提示条（仅 canOps 管理员）与「本期不续」徽标/按钮", () => {
    // 1. 正常登录态（state="ok"）：首页不占版面，无 #sessbar
    const okHtml = page(O, "#/");
    ok(!okHtml.includes('id="sessbar"'), "正常登录态首页不应渲染 #sessbar");

    // 2. 开启自动续登时的临期态（state="expiring", auto_relogin=true）：由后台无感续登，首页不弹 #sessbar
    const OV_EXP_AUTO = structuredClone(OV);
    OV_EXP_AUTO.fleet.ops.session = {logged_in: true, at: OV.generated - 38 * 3600, until: OV.generated + 6 * 3600, state: "expiring", auto_relogin: true, relogin_state: "ok", probe_t: OV.generated - 1800, probe_err: null, lost_at: null, lost_why: null};
    const OEA = ovCtx(OV_EXP_AUTO, RR, "#/");
    run(OEA, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OEA, "view").innerHTML.includes('id="sessbar"'), "开启自动续登时 expiring 由后台无感续登，不应渲染 #sessbar");

    // 3. 关闭自动续登且快过期（state="expiring", auto_relogin=false）：仅对 canOps 管理员显示温和提示条与无验证码「重新连接」
    const OV_EXP = structuredClone(OV);
    OV_EXP.fleet.ops.session = {logged_in: true, at: OV.generated - 38 * 3600, until: OV.generated + 6 * 3600, state: "expiring", auto_relogin: false, relogin_state: "off", probe_t: OV.generated - 1800, probe_err: null, lost_at: null, lost_why: null};
    const OE = ovCtx(OV_EXP, RR, "#/");
    run(OE, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hExp = el(OE, "view").innerHTML;
    clean(hExp, "sessionBar expiring");
    has(hExp, 'id="sessbar"', "关闭自动续登时 expiring 应渲染 #sessbar");
    has(hExp, "平台登录即将过期", "expiring 应显示温和提示文案");
    has(hExp, ">重新连接</button>", "expiring 应提供无验证码「重新连接」按钮");
    ok(!hExp.includes('class="lanbar bad"'), "expiring 不应使用醒目红条样式");

    // 普通用户（非 canOps）：即使 expiring/expired 也不渲染 #sessbar
    run(OE, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OE, "view").innerHTML.includes('id="sessbar"'), "普通用户首页不应渲染 #sessbar");

    // 4. 关闭自动续登且已失效（state="expired", auto_relogin=false）+ 开启 auto_renew + 单台「本期不续」豁免
    const OV_LOST = structuredClone(OV);
    OV_LOST.fleet.ops.session = {logged_in: false, at: null, until: null, state: "expired", auto_relogin: false, relogin_state: "off", probe_t: OV.generated - 600, probe_err: null, lost_at: OV.generated - 600, lost_why: "令牌失效"};
    const srvB = OV_LOST.fleet.servers.find(x => x.id === "srv-b");
    OV_LOST.fleet.ops.auto_renew = {enabled: true, window_h: 24, force_warn_min: 60, force_renew_min: 30,
      skip: {"srv-b": {lease_end: srvB.lease_end, by: "boss", t: OV.generated - 300}}, tried: {}};
    const OL = ovCtx(OV_LOST, RR, "#/");
    run(OL, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hLost = el(OL, "view").innerHTML;
    clean(hLost, "sessionBar expired");
    has(hLost, 'class="lanbar bad" id="sessbar"', "关闭自动续登且 expired 应渲染醒目红条");
    has(hLost, ">重新连接</button>", "expired 应提供无验证码「重新连接」按钮");
    ok(!hLost.includes("验证码") && !hLost.includes("plogin"), "expired 提示条不得残留验证码或 plogin");

    // 组内卡片与抽屉展示「本期不续」徽标与「恢复自动续租」/「本期不续」切换按钮
    const hFleet = page(OL, "#/hosts/scm");
    clean(hFleet, "fleet skipBadge");
    has(hFleet, ">本期不续</span>", "标了本期不续的服务器卡片应显示「本期不续」徽标");
    const hDrwB = page(OL, "#/hosts/scm/srv/srv-b");
    clean(hDrwB, "fleet srv-b drawer");
    has(hDrwB, ">本期不续</span>", "已豁免服务器抽屉概况区应显示「本期不续」徽标");
    const hDrwBMenu = run(OL, '(() => { POP = {k: "menu:srv-more", id: "srv-b"}; const s = srvDrawer("srv-b"); POP = null; return s; })()');
    has(hDrwBMenu, "恢复自动续租", "已豁免服务器抽屉「更多 ▾」应显示「恢复自动续租」");
    const hDrwDMenu = run(OL, '(() => { POP = {k: "menu:srv-more", id: "srv-d"}; const s = srvDrawer("srv-d"); POP = null; return s; })()');
    clean(hDrwDMenu, "fleet srv-d drawer");
    has(hDrwDMenu, "本期不续", "开启自动续租后未豁免服务器抽屉「更多 ▾」应显示「本期不续」");
  });

  t("overview", "#321/#917 异常停机自动拉起单台「不自动拉起」徽标/按钮与关闭自动续登时的未登录提示条", () => {
    const OV_REC = structuredClone(OV);
    OV_REC.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", auto_relogin: false, relogin_state: "off", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_REC.fleet.ops.auto_renew = {enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_REC.fleet.ops.auto_recover = {enabled: true, down_min: 3,
      skip: {"srv-d": {by: "boss", t: OV.generated - 300}}, tried: {}, cooldown: {}};
    const OR = ovCtx(OV_REC, RR, "#/");
    run(OR, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hHome = el(OR, "view").innerHTML;
    clean(hHome, "sessionBar auto_recover");
    has(hHome, 'class="lanbar bad" id="sessbar"', "关闭自动续登且仅开 auto_recover 未登录时首页应渲染醒目告警条");
    has(hHome, "自动拉起已暂停", "告警条文案应提及自动拉起");
    has(hHome, ">重新连接</button>", "应提供无验证码「重新连接」按钮");
    ok(!hHome.includes("fcapin") && !hHome.includes("plogin"), "首页不得残留手动验证码或 plogin 入口");

    const hFleet = page(OR, "#/hosts/scm");
    clean(hFleet, "fleet skipRecoverBadge");
    has(hFleet, ">不自动拉起</span>", "已豁免主机卡片应显示「不自动拉起」徽标");
    const hDrwD = page(OR, "#/hosts/scm/srv/srv-d");
    clean(hDrwD, "fleet srv-d recover drawer");
    has(hDrwD, ">不自动拉起</span>", "已豁免主机抽屉概况区应显示「不自动拉起」徽标");
    has(run(OR, '(() => { POP = {k: "menu:srv-more", id: "srv-d"}; const s = srvDrawer("srv-d"); POP = null; return s; })()'), "恢复自动拉起", "已豁免主机抽屉「更多 ▾」应显示「恢复自动拉起」");
    has(run(OR, '(() => { POP = {k: "menu:srv-more", id: "srv-e"}; const s = srvDrawer("srv-e"); POP = null; return s; })()'), "不自动拉起", "掉线未豁免主机抽屉「更多 ▾」也应显示「不自动拉起」");
    const hHostA = page(OR, "#/host/srv-a");
    clean(hHostA, "host srv-a recover button");
    has(run(OR, '(() => { POP = {k: "menu:host-page-more", id: "srv-a"}; const s = hostPage("srv-a"); POP = null; return s; })()'), "不自动拉起", "自用主机页「更多 ▾」应显示「不自动拉起」");

    // #1096：自动拉起公用池候补、提交前退避与硬熔断状态在卡片与抽屉均清晰展示
    OV_REC.fleet.ops.auto_recover = {
      enabled: true, down_min: 3, cool_min: 30, fault_recheck_s: 60, skip: {},
      retry: {"srv-e": {kind: "pool_full", pool_attempts: 2, next_at: OV.generated + 180}},
      tried: {"srv-d": {ok: false, submit_sent: true, phase: "uncertain", err: "轮询超时"}},
      cooldown: {},
    };
    const OR2 = ovCtx(OV_REC, RR, "#/hosts/scm");
    run(OR2, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hFleet2 = el(OR2, "view").innerHTML;
    clean(hFleet2, "fleet recover status cards");
    has(hFleet2, "公用池暂满，持续守候中（第 2 次", "候补主机卡片应展示公用池持续守候进度");
    has(hFleet2, "提交结果未确认，已自动停用（阻止重复开机）", "已发提交未知主机卡片应展示自动停用提示");
    const hDrwE2 = page(OR2, "#/hosts/scm/srv/srv-e");
    clean(hDrwE2, "fleet srv-e recover pool_full drawer");
    has(hDrwE2, "自动拉起", "详情抽屉应显示自动拉起状态行");
    has(hDrwE2, "公用池暂满，持续守候中", "详情抽屉应展示持续守候原因");
  });

  t("overview", "#750/#917 总览常驻平台登录态与自动续登胶囊（零手动验证码/补登弹窗、熔断与冷却提示、XSS 防护）", () => {
    const count = (s, sub) => s.split(sub).length - 1;
    // 1. 正常登录态（state="ok", auto_relogin=true）：无 #sessbar、无手动补登按钮，总览顶栏静默展示剩余有效期胶囊
    const OV_OK = structuredClone(OV);
    OV_OK.fleet.ops.session = {logged_in: true, at: OV.generated - 12 * 3600, until: OV.generated + 36 * 3600, state: "ok", auto_relogin: true, relogin_state: "ok", relogin_at: OV.generated - 12 * 3600, relogin_reason: "expiring", lead_h: 12, cool_min: 30, probe_t: OV.generated - 900, probe_err: null, lost_at: null, lost_why: null};
    const OO = ovCtx(OV_OK, RR, "#/");
    run(OO, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topOk = el(OO, "top").innerHTML, viewOk = el(OO, "view").innerHTML, hOk = topOk + viewOk;
    clean(hOk, "#917 home ok");
    ok(!hOk.includes('id="sessbar"'), "正常态不渲染 #sessbar");
    has(topOk, 'id="home-psess"', "正常态应在总览顶栏渲染平台登录态胶囊");
    ok(!viewOk.includes('id="home-psess"'), "正常态平台登录态胶囊不应留在内容区");
    has(topOk, "平台登录 · 剩 ", "正常态应显示剩余有效期");
    has(topOk, run(OO, `ts(${OV_OK.fleet.ops.session.until})`), "悬停提示应含精确到期时刻");
    has(topOk, run(OO, `ts(${OV_OK.fleet.ops.session.probe_t})`), "悬停提示应含最近探活时刻");
    has(topOk, "自动续登：已开启", "悬停提示应含自动续登状态");
    ok(!hOk.includes("home-plogin") && !hOk.includes("fcapin") && !hOk.includes("cap-code"), "正常态全页不得残留 plogin / fcapin / cap-code");
    ok(count(hOk, 'id="home-reconnect"') === 0, "正常在线态不应渲染重连按钮");

    // 2. 自动续登熔断（tripped=true）：#sessbar 标红并转义 XSS，顶栏不再渲染重复 homeSessionPill，全页仅 1 处无验证码 #home-reconnect
    const OV_TRIP = structuredClone(OV_OK);
    OV_TRIP.fleet.ops.session = {...OV_OK.fleet.ops.session, logged_in: false, state: "expired", relogin_state: "tripped", tripped: true, tripped_at: OV.generated - 120, tripped_why: '密码错误<img src=x onerror=alert(1)>', tripped_kind: "error"};
    const OT = ovCtx(OV_TRIP, RR, "#/");
    run(OT, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topTrip = el(OT, "top").innerHTML, viewTrip = el(OT, "view").innerHTML, hTrip = topTrip + viewTrip;
    clean(hTrip, "#917 tripped");
    has(viewTrip, 'class="lanbar bad" id="sessbar"', "熔断态应渲染红色 #sessbar");
    has(viewTrip, "平台自动续登已暂停", "暂停条应显示明确标题");
    ok(!hTrip.includes("<img src=x"), "熔断原因必须经 esc 转义防 XSS");
    ok(!topTrip.includes('id="home-psess"'), "#sessbar 展开时顶栏应隐藏重复 homeSessionPill");
    ok(count(hTrip, 'id="home-reconnect"') === 1, "熔断态全页只能有 1 处 #home-reconnect（不重复）");

    // 3. 防异地互踢冷却（relogin_state="cooldown"）：#sessbar 标橙展示冷却时间与原因，顶栏不重复显示胶囊，唯一重连按钮
    const OV_COOL = structuredClone(OV_OK);
    OV_COOL.fleet.ops.session = {...OV_OK.fleet.ops.session, logged_in: false, state: "expired", relogin_state: "cooldown", cooldown_until: OV.generated + 1800, cooldown_why: "短时间内再次被异地登录踢下线"};
    const OCL = ovCtx(OV_COOL, RR, "#/");
    run(OCL, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hCool = el(OCL, "top").innerHTML + el(OCL, "view").innerHTML;
    clean(hCool, "#917 cooldown");
    has(el(OCL, "view").innerHTML, 'class="lanbar" id="sessbar"', "冷却态应渲染橙色提示条");
    has(el(OCL, "view").innerHTML, "平台自动续登冷却中", "冷却条文案应明确");
    ok(!el(OCL, "top").innerHTML.includes('id="home-psess"'), "#sessbar 冷却条展开时顶栏不应重复显示胶囊");
    ok(count(hCool, 'id="home-reconnect"') === 1, "冷却态全页只能有 1 处 #home-reconnect");

    // 4. 关闭自动续登且 none、自动运维全关：无 #sessbar，胶囊标红并带唯一无验证码重连按钮
    const OV_NONE = structuredClone(OV_OK);
    OV_NONE.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", auto_relogin: false, relogin_state: "off", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_NONE.fleet.ops.auto_renew = {enabled: false, pool_enabled: false, any_enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_NONE.fleet.ops.auto_recover = {enabled: false, down_min: 3, skip: {}, tried: {}, cooldown: {}};
    const ON = ovCtx(OV_NONE, RR, "#/");
    run(ON, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topNone = el(ON, "top").innerHTML, hNone = topNone + el(ON, "view").innerHTML;
    ok(!hNone.includes('id="sessbar"'), "自动运维关闭且未登录时不渲染 #sessbar");
    has(topNone, 'class="psess bad" id="home-psess"', "未登录胶囊应标红且位于顶栏");
    has(topNone, "平台未登录", "未登录应显示「平台未登录」");
    ok(count(hNone, 'id="home-reconnect"') === 1, "关闭自动续登且未登录胶囊应提供唯一无验证码重连按钮");

    // 5. 非管理员或无平台操作许可的管理员不展示胶囊
    run(OO, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!(el(OO, "top").innerHTML + el(OO, "view").innerHTML).includes('id="home-psess"'), "普通用户不应展示平台登录态胶囊");
    run(OO, 'ME = {name: "boss", admin: true, ops: false, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!(el(OO, "top").innerHTML + el(OO, "view").innerHTML).includes('id="home-psess"'), "无 ops 许可的管理员不应展示平台登录态胶囊");

    // 5b. #775/#917/#1173 统一「主机」页（#/hosts 及 3 个子 Tab）的平台告警条与唯一 #home-reconnect 契约
    for (const [label, snap, barExpected] of [["ok", OV_OK, false], ["tripped", OV_TRIP, true], ["cooldown", OV_COOL, true]]) {
      for (const tabHash of ["#/hosts", "#/hosts/scm", "#/hosts/custom"]) {
        const OH = ovCtx(snap, RR, tabHash);
        run(OH, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
        const hh = el(OH, "view").innerHTML;
        ok(hh.includes('id="sessbar"') === barExpected, `${tabHash} (${label}) #sessbar 预期=${barExpected}`);
        const wantBtn = barExpected ? 1 : 0;
        ok(count(hh, 'id="home-reconnect"') === wantBtn, `${tabHash} (${label}) #home-reconnect 数量应为 ${wantBtn}，实际 ${count(hh, 'id="home-reconnect"')}`);
      }
    }
    // 普通用户与未配 SCM 环境在 #/hosts 各 Tab 绝不误显 #sessbar 或 #home-reconnect
    const OHU = ovCtx(OV_TRIP, RR, "#/hosts");
    run(OHU, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OHU, "view").innerHTML.includes('id="sessbar"') && !el(OHU, "view").innerHTML.includes('id="home-reconnect"'), "普通用户在 #/hosts 不得误显平台重连入口");
    const OV_NOSCM = structuredClone(OV_TRIP);
    OV_NOSCM.fleet = null;
    const OHN = ovCtx(OV_NOSCM, RR, "#/hosts");
    run(OHN, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OHN, "view").innerHTML.includes('id="sessbar"') && !el(OHN, "view").innerHTML.includes('id="home-reconnect"'), "未配置 SCM 时 #/hosts 不得误显平台重连入口");

    // 5c. #917 预审回归：原型键 relogin_reason 防污染、越界时间戳 safeTs 防 NaN、抽屉/胶囊展示 FERR、reloginState 四处同口径
    const OV_EDGE = structuredClone(OV_OK);
    OV_EDGE.fleet.ops.session = {
      ...OV_OK.fleet.ops.session,
      logged_in: true, state: "ok", auto_relogin: true, relogin_state: "ok",
      until: 1e15, at: 1e15, probe_t: 1e15, relogin_at: 1e15, relogin_reason: "toString",
    };
    const OE1 = ovCtx(OV_EDGE, RR, "#/hosts/scm/auto");
    run(OE1, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hEdge = el(OE1, "top").innerHTML + el(OE1, "view").innerHTML + el(OE1, "drwp").innerHTML;
    ok(!hEdge.includes("native code"), "relogin_reason='toString' 绝不可读原型链渲染 native code");
    ok(!hEdge.includes("NaN"), "越界时间戳 1e15 必须经 safeTs 过滤，绝不泄露 NaN");
    // 越界 cooldown_until 也不得泄露 NaN
    const OV_COOL_BIG = structuredClone(OV_COOL);
    OV_COOL_BIG.fleet.ops.session = {...OV_COOL.fleet.ops.session, cooldown_until: 1e15};
    const OCB = ovCtx(OV_COOL_BIG, RR, "#/");
    run(OCB, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!(el(OCB, "top").innerHTML + el(OCB, "view").innerHTML).includes("NaN"), "越界 cooldown_until 绝不泄露 NaN");
    // 自动运维抽屉 #ao-relogin 与未展 #sessbar 的顶栏胶囊必须展示 FERR 重连错误
    run(OE1, 'FERR = "平台网络超时 504"; render(true)');
    has(el(OE1, "drwp").innerHTML, "平台网络超时 504", "自动运维抽屉 #ao-relogin 必须展示重连失败错误 FERR");
    run(ON, 'FERR = "重连鉴权失败"; render(true)');
    has(el(ON, "top").innerHTML, "重连鉴权失败", "首页 #sessbar 未展开时顶栏胶囊应展示重连失败错误 FERR");
    // syncLine / scmMoreMenu / sessionMeta 对仅设 relogin_state="tripped" 及已过期冷却口径一致
    const OV_ONLY_RL = structuredClone(OV_NONE);
    OV_ONLY_RL.fleet.ops.auto_relogin = {enabled: false, lead_h: 12, cool_min: 30};
    OV_ONLY_RL.fleet.ops.session = {logged_in: false, state: "expired", auto_relogin: false, relogin_state: "tripped", tripped_why: "凭据无效"};
    const OOR = ovCtx(OV_ONLY_RL, RR, "#/hosts/scm");
    run(OOR, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hOnlyRl = el(OOR, "view").innerHTML;
    has(hOnlyRl, "续登已暂停", "仅设 relogin_state='tripped' 时 syncLine 应同步识别暂停");
    has(hOnlyRl, 'style="background:var(--bad)"', "onCnt=0 且熔断时「更多 ▾」应透传红点");
    const OV_EXPIRED_COOL = structuredClone(OV_OK);
    OV_EXPIRED_COOL.fleet.ops.session = {...OV_OK.fleet.ops.session, logged_in: false, state: "expired", relogin_state: "cooldown", cooldown_until: OV.generated - 60, cooldown_why: "旧冷却"};
    const OEC = ovCtx(OV_EXPIRED_COOL, RR, "#/hosts/scm");
    run(OEC, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OEC, "view").innerHTML.includes("续登冷却中"), "已过期 cooldown_until < D.generated 时 syncLine 不得误显冷却中");

    // 5d. #934 瞬态退避自愈（backoff）黄色呈现、在线态次要重连入口、权限隐藏、在途禁用、XSS 与越界时间戳对抗
    const OV_BO = structuredClone(OV_OK);
    OV_BO.fleet.ops.session = {
      ...OV_OK.fleet.ops.session,
      logged_in: false, state: "expired", auto_relogin: true, relogin_state: "backoff",
      backoff: {attempts: 2, max_attempts: 3, next_retry_at: OV.generated + 7200, at: OV.generated - 30, last_error: '502 Bad Gateway<img src=x onerror=alert(1)>'},
    };
    const OBO = ovCtx(OV_BO, RR, "#/");
    run(OBO, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topBo = el(OBO, "top").innerHTML, viewBo = el(OBO, "view").innerHTML, hBo = topBo + viewBo;
    clean(hBo, "#934 backoff home");
    ok(!topBo.includes('id="home-psess"'), "退避态 #sessbar 展开时顶栏应隐藏重复平台胶囊");
    has(viewBo, 'class="lanbar" id="sessbar"', "退避态顶部提示条应为黄色 .lanbar");
    has(viewBo, "平台自动续登等待重试", "重试态提示条标题应明确");
    has(viewBo, "2/3", "退避态提示条应展示当前尝试次数 2/3");
    has(viewBo, run(OBO, `ts(${OV_BO.fleet.ops.session.backoff.next_retry_at})`), "退避态提示条应以 ts() 格式化下次自动重试时刻");
    ok(!hBo.includes("<img src=x"), "退避原因必须经 esc 转义防 XSS");
    ok(count(hBo, 'id="home-reconnect"') === 1, "退避态全页仅 1 处 #home-reconnect");
    // 平台服务器卡标题行 syncLine、自动运维抽屉 #ao-relogin 与池余量弹窗同步呈现黄色退避态
    const scmBo = page(OBO, "#/hosts/scm");
    clean(scmBo, "#934 backoff scm");
    has(scmBo, "自动续登重试中（2/3）", "syncLine 应呈现黄色重试计数");
    has(scmBo, 'style="background:var(--warn)"', "重试态「更多 ▾」入口点应标黄");
    const aoBo = drw(OBO, "#/hosts/scm/auto");
    clean(aoBo, "#934 backoff auto drawer");
    has(aoBo, "自动续登 重试中 2/3", "自动运维抽屉徽标应标明重试中 2/3");
    has(aoBo, "重试进度", "自动运维抽屉 KV 应展示重试进度");
    has(aoBo, 'class="rn-state warn"', "自动运维抽屉应以黄色提示框展示等待重试提示");
    has(aoBo, 'id="ao-reconnect"', "自动运维抽屉重试态应提供重连按钮");
    const popBo = run(OBO, '(() => { POP = {k: "pools", id: "", route: "#/hosts/scm", trigger: "fleet-more"}; const s = scmMoreMenu(); POP = null; return s; })()');
    has(popBo, "平台自动续登等待重试", "池余量弹窗应同步展示等待重试提示");
    // 越界时间戳 next_retry_at=1e15 绝不泄露 NaN；关闭 auto_relogin 时不误显退避
    const OV_BO_EDGE = structuredClone(OV_BO);
    OV_BO_EDGE.fleet.ops.session.backoff.next_retry_at = 1e15;
    const OBE = ovCtx(OV_BO_EDGE, RR, "#/");
    run(OBE, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!(el(OBE, "top").innerHTML + el(OBE, "view").innerHTML).includes("NaN"), "越界 next_retry_at 绝不泄露 NaN");
    ok(run(OBE, 'reloginState({...D.fleet.ops.session, auto_relogin: false}) === "off"'), "关闭 auto_relogin 时 reloginState 应为 off 而非 backoff");
    // 在线正常态（logged_in=true, state=ok）：syncLine 精简为「在线」，重连收进「更多 ▾」与 #ao-relogin，并遵循权限与在途互斥守卫
    const OON = ovCtx(OV_OK, RR, "#/hosts/scm");
    run(OON, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const scmOn = el(OON, "view").innerHTML;
    clean(scmOn, "#934 online scm");
    has(text(scmOn), "· 在线", "正常在线态平台卡标题行应显示精简在线状态");
    ok(!scmOn.includes('class="lnk" data-fop="reconnect"'), "正常在线态不再在标题行平铺行内重连链接");
    const scmMoreOn = run(OON, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()');
    has(scmMoreOn, 'data-fop="reconnect"', "正常在线态「更多 ▾」菜单内应保留重连入口");
    const aoOn = drw(OON, "#/hosts/scm/auto");
    clean(aoOn, "#934 online auto drawer");
    has(aoOn, 'class="btn mini-btn" id="ao-reconnect" data-fop="reconnect"', "正常在线态 #ao-relogin 应保留次要（非 .pri）重新连接按钮");
    ok(!aoOn.includes('class="btn mini-btn pri" id="ao-reconnect"'), "正常在线态 #ao-reconnect 不得使用主按钮 .pri 样式");
    // 在途平台操作时禁用在线态重连入口
    run(OON, 'D.fleet.ops.op = {kind: "sync", active: true, t0: D.generated, ids: [], steps: []}; render(true)');
    ok(/data-fop="reconnect"[^>]*disabled/.test(el(OON, "drwp").innerHTML), "在途平台操作时 #ao-reconnect 必须禁用");
    ok(/data-fop="reconnect"[^>]*disabled/.test(run(OON, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()')), "在途平台操作时「更多 ▾」重新连接必须禁用");
    // 无 ops 许可的公网管理员与普通用户严禁展示在线态/退避态重连按钮
    run(OON, 'D.fleet.ops.op = null; ME = {name: "boss", admin: true, ops: false, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OON, "drwp").innerHTML.includes('id="ao-reconnect"') && !run(OON, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()').includes('data-fop="reconnect"'), "无 ops 许可管理员不得展示在线态重连按钮");
    run(OBO, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!(el(OBO, "top").innerHTML + el(OBO, "view").innerHTML).includes("home-psess") && !(el(OBO, "view").innerHTML).includes("sessbar"), "普通用户不得展示退避胶囊或提示条");

    // 4c. #775 独立主机工作盘告警唯一实现 workDiskAlertState：软配额预警（quota_warn）与 work_disk.disk_gate 均同步反映到 #/hosts/custom 摘要与告警条
    const OV_WD = structuredClone(OV_OK);
    OV_WD.hosts.push({
      id: "ext-quota-1", label: "EXT-Q1", worker_up: true, standalone: true, transport: "agent", log: [],
      caps: {source: "hosts", link: "agent", ops: ["status", "queue", "log"], runner: "worker", home: ["local", "ext-quota-1"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", cls: "b-mute"}],
      status: {t: OV.generated, running: [], waiting: [], info: {nproc: 8, gpus: []}},
      work_disk: {root: "/data/work", total: 600 * 1073741824, free: 500 * 1073741824, used: 100 * 1073741824, work_b: 95 * 1073741824, warn_gb: 20, stop_gb: 10, quota_gb: 100, low: false, quota_warn: true, projects: {}, dirs: [], reclaimable: []},
    });
    const OWD = ovCtx(OV_WD, RR, "#/hosts/custom");
    const hCustomQ = el(OWD, "view").innerHTML;
    has(hCustomQ, "1 台接近软配额", "quota_warn 独立机在 #/hosts/custom 摘要条应显示接近软配额");
    has(hCustomQ, 'class="fs warn"', "quota_warn 摘要项应标 warn 色");
    has(hCustomQ, "接近软配额 100 GiB", "#/hosts/custom 应渲染独立主机软配额告警正文");
    // work_disk.disk_gate.on 且 status.disk_gate = {on: false} 时不得被真值对象短路漏判（#775 预审回归）
    run(OWD, 'const h = D.hosts.find(x => x.id === "ext-quota-1"); h.status.disk_gate = {on: false, free_gb: 500}; h.work_disk.disk_gate = {on: true, why: "可用空间不足 10 GiB"}; render(true)');
    const hCustomG = el(OWD, "view").innerHTML;
    has(hCustomG, "1 台空间告警", "status.disk_gate.on=false 而 work_disk.disk_gate.on=true 时应标为空间告警");
    has(hCustomG, 'class="fs bad"', "disk_gate 摘要项应标 bad 色");
    has(page(OWD, "#/host/ext-quota-1"), "磁盘闸门已触发", "单机页应共用 workDiskAlertState 显示 work_disk.disk_gate");
    // fleetops onFleetPage()：#/hosts/scm 与 #/people 上触发 #fpanel 自动滚动，其余页不误触发（#775 预审回归）
    for (const [hsh, want] of [["#/hosts/scm", true], ["#/people", true], ["#/hosts", false], ["#/colab", false], ["#/", false]]) {
      const OFP = ovCtx(OV_OK, RR, hsh);
      ok(run(OFP, "onFleetPage()") === want, `onFleetPage() 在 ${hsh} 预期=${want}`);
    }

    // 5. 移动端 .pop 锁定防位移：CSS 规则 + pointerdown/mousedown 锁住 fitPops 与 body.pop-tap-lock，解锁后恢复
    has(ovHtml, "body.pop-tap-lock #tabbar", "CSS 应在 pop-tap-lock 期间保持隐藏底栏");
    has(ovHtml, "body.pop-tap-lock .pop", "移动端 CSS 应在 pop-tap-lock 期间保持 .pop 贴底");
    has(ovHtml, "body.pop-tap-lock #drw .pane", "移动端 CSS 应在 pop-tap-lock 期间保持抽屉底部对齐 --kb");
    const OLK = ovCtx(OV_OK, RR, "#/");
    const lkRes = run(OLK, `(() => {
      const popNode = {kind: "pop"};
      const inp = {matches: s => s.includes("input"), closest: q => q === ".pop" ? popNode : null};
      const btn = {closest: q => q === ".pop" ? popNode : q.includes("button") ? btn : null};
      const out = {closest: () => null};
      document.activeElement = inp;
      const hitBtn = isPopTapAct(btn), hitInp = isPopTapAct(inp), hitOut = isPopTapAct(out);
      const SP = {};
      document.documentElement.style.setProperty = (k, v) => { SP[k] = v; };
      document.querySelectorAll = () => [];
      visualViewport = {height: 500, offsetTop: 0}; innerHeight = 800;
      fitPops();
      const kbBefore = SP["--kb"];
      popTapLock();
      const lockedCls = document.body.classList.contains("pop-tap-lock");
      visualViewport = {height: 800, offsetTop: 0};
      fitPops();
      const kbWhileLocked = SP["--kb"];
      popTapUnlock(0);
      const unlockedCls = document.body.classList.contains("pop-tap-lock");
      const kbAfterUnlock = SP["--kb"];
      return {hitBtn, hitInp, hitOut, kbBefore, lockedCls, kbWhileLocked, unlockedCls, kbAfterUnlock};
    })()`);
    ok(lkRes.hitBtn && !lkRes.hitInp && !lkRes.hitOut, "isPopTapAct 应仅匹配同一 .pop 内的非输入按钮: " + JSON.stringify(lkRes));
    ok(lkRes.kbBefore === "300px" && lkRes.lockedCls && lkRes.kbWhileLocked === "300px", "锁定期应加 body.pop-tap-lock 并冻结 --kb 更新: " + JSON.stringify(lkRes));
    ok(!lkRes.unlockedCls && lkRes.kbAfterUnlock === "0px", "解锁后应移除 pop-tap-lock 并重新量 --kb: " + JSON.stringify(lkRes));
  });

  ta("overview", "#356 组内统一「自动运维」右侧抽屉渲染、权限控制、保存交互与移动端响应式样式", async () => {
    const OV_AC = structuredClone(OV);
    OV_AC.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_AC.fleet.ops.auto_renew = {enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_AC.fleet.ops.auto_recover = {enabled: false, down_min: 3, skip: {}, tried: {}, cooldown: {}};

    // 1. 管理员+ops：首页顶栏不再渲染自动运维入口（#388），平台服务器页保留「自动运维」抽屉入口（#775）；默认关闭且未登录时不弹 #sessbar
    const OA = accCtx(OV_AC, {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}, "#/");
    run(OA, "render(true)");
    const topHome = el(OA, "top").innerHTML;
    clean(topHome, "home topbar without auto-ops-home");
    ok(!topHome.includes('id="auto-ops-home"') && !topHome.includes("auto-ops-"), "管理员首页顶栏不应再显示「自动运维」按钮");
    ok(!topHome.includes("auto-cfg-") && !topHome.includes("auto-form"), "首页顶栏不应再挂复杂下拉表单浮层");
    ok(run(OA, 'navModel({kind: "home"}).top.some(x => x.k === "hosts" && x.href === "#/hosts")'), "导航模型顶层应提供统一「主机」入口");
    ok(!el(OA, "view").innerHTML.includes('id="sessbar"'), "自动续租与自动拉起均关闭且未登录时首页不应显示补登条");

    // 2. 组内服务器页：删除旧页内折叠卡片，标题行「更多 ▾」内提供「自动运维」抽屉入口（#/hosts/scm/auto）
    const hFleet = page(OA, "#/hosts/scm");
    clean(hFleet, "fleet page without inline autoOpsCard");
    has(hFleet, 'id="fleet-more"', "组内服务器标题行应显示「更多 ▾」动作菜单按钮");
    const hFleetMore = run(OA, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()');
    has(hFleetMore, 'id="auto-ops-fleet"', "组内「更多 ▾」菜单应包含「自动运维」入口");
    has(hFleetMore, 'data-drw="#/hosts/scm/auto"', "组内「自动运维」菜单项应通过 data-drw 打开抽屉");
    ok(!hFleet.includes("展开并定位到下方"), "组内「自动运维」按钮提示文案不应再提下方折叠模块");
    ok(!hFleet.includes('id="fleet-auto-ops"'), "组内服务器页正文不应再渲染旧页内折叠模块");
    ok(!hFleet.includes("auto-cfg-"), "组内操作区不应残留旧 autoCfgPop 按钮");

    const openHtml = drw(OA, "#/hosts/scm/auto");
    clean(openHtml, "fleet autoOpsDrawer");
    has(openHtml, 'id="fleet-auto-ops"', "打开 #/hosts/scm/auto 应在抽屉内渲染自动运维主体");
    has(openHtml, 'id="ao-relogin"', "自动运维抽屉应包含平台自动续登区块");
    has(openHtml, 'id="ao-guard"', "自动运维抽屉应包含保活守护区块");
    has(openHtml, 'id="ao-renew"', "自动运维抽屉应包含自动续租区块");
    has(openHtml, 'id="ao-recover"', "自动运维抽屉应包含平台异常停机自动拉起区块");
    has(openHtml, "平台自动续登", "应包含平台自动续登开关标题");
    has(openHtml, "算力池优雅自动续租", "应包含算力池优雅自动续租开关标题");
    has(openHtml, "组内他人机自动续租", "应包含组内自动续租分组标题");
    has(openHtml, "平台异常停机自动拉起", "应包含平台异常停机自动拉起分组标题");
    has(openHtml, 'data-aofold="relogin"', "平台自动续登参数应默认收进折叠");
    has(openHtml, 'data-aofold="guard"', "保活守护参数应默认收进折叠");
    has(openHtml, 'data-aofold="renew"', "自动续租参数应默认收进折叠");
    has(openHtml, 'data-aofold="recover"', "异常拉起参数应默认收进折叠");
    has(openHtml, 'data-acsw="auto_relogin"', "应包含 auto_relogin 开关");
    has(openHtml, 'data-acnum="auto_relogin_lead_h"', "应包含临期提前续登输入框");
    has(openHtml, 'data-acnum="auto_relogin_cool_min"', "应包含异地互踢冷却输入框");
    has(openHtml, 'data-acsw="pool_auto_renew"', "应包含 pool_auto_renew 开关");
    has(openHtml, 'data-acsw="auto_renew"', "应包含 auto_renew 开关");
    has(openHtml, 'data-acnum="auto_renew_drain_h"', "应包含硬排空提前量输入框");
    has(openHtml, 'data-acnum="grace_stop_min"', "应包含强续前优雅停输入框");
    has(openHtml, 'data-acsw="auto_renew_ignore_mine_lw"', "应包含非池自用机本地盘忽略勾选框");
    has(openHtml, "组内他人机仍严格拦住本地盘大写入", "应说明算力池与组内他人机差异");
    has(openHtml, 'data-acsw="auto_recover"', "应包含 auto_recover 开关");
    ok(!openHtml.includes("data-gdsave"), "不再并存第二套保活守护独立保存按钮");
    has(openHtml, 'class="dft ao-dft"', "抽屉底部应包含固定操作栏");
    has(openHtml, 'data-acsave', "应包含自动运维唯一保存按钮");
    has(drw(OA, "#/hosts/scm/auto"), 'id="fleet-auto-ops"', "历史地址 #/hosts/scm/auto 也应直接打开自动运维抽屉");
    drw(OA, "#/hosts/scm/auto");

    // 3. 草稿校验、保存交互（POST /fleet/op/auto_config）、重置与关闭抽屉清理
    ok(run(OA, "autoPayload() === null"), "未修改任何配置时保存 payload 应为空");
    fire(OA, "change", {dataset: {acsw: "auto_renew_ignore_mine_lw"}, checked: true});
    ok(run(OA, "autoPayload()?.auto_renew_ignore_mine_lw === true"), "勾选忽略自用机本地盘风险后应产出保存 payload");
    run(OA, "autoReset()");
    ok(run(OA, "ACFG === null && autoPayload() === null"), "点击重置应清空未保存草稿");
    fire(OA, "input", {dataset: {acnum: "force_warn_min"}, value: "20"});
    fire(OA, "input", {dataset: {acnum: "force_renew_min"}, value: "30"});
    ok(run(OA, 'autoCheck().errs.some(e => e.includes("临期强续门槛不能大于临期强续预警"))'), "强续门槛大于预警时应报错");
    ok(run(OA, "autoPayload() === null"), "强续门槛大于预警时不应允许保存");
    fire(OA, "change", {dataset: {acsw: "auto_renew"}, checked: true});
    fire(OA, "input", {dataset: {acnum: "force_warn_min"}, value: "60"});
    fire(OA, "input", {dataset: {acnum: "force_renew_min"}, value: "30"});
    ok(run(OA, "autoPayload()?.auto_renew === true"), "修正为合法改动后应产出保存 payload");
    run(OA, `AC_POSTS = []; fleetPost = async (act, body) => { AC_POSTS.push([act, body]); return {...fops(), t: D.generated + 10, session: {...fops().session, auto_relogin: false, relogin_state: "off"}, auto_relogin: {...fops().auto_relogin, enabled: false}, auto_renew: {...fops().auto_renew, enabled: true}}; }; collectNow = async () => {};`);
    await run(OA, "autoSave()");
    ok(run(OA, "AC_POSTS.length === 1 && AC_POSTS[0][0] === 'auto_config' && AC_POSTS[0][1].auto_renew === true"), "保存应提交至 POST /fleet/op/auto_config");
    has(el(OA, "drwp").innerHTML, "自动运维设置已保存并热生效", "保存成功后抽屉内应展示热生效反馈");
    run(OA, "closeDrw()");
    ok(run(OA, "DKEY === null && ACFG === null && GDDRAFT === null"), "关闭自动运维抽屉应清理非 busy 草稿与旧提示");

    // 热生效后（关闭自动续登且开启自动续租）跳回首页，未登录平台立即出现告警与重连条
    const hHomeAfter = page(OA, "#/");
    has(hHomeAfter, 'class="lanbar bad" id="sessbar"', "关闭自动续登且开启自动续租后首页应立即显示平台告警提示条");

    // 4. 权限控制：普通用户完全不可见且打不开抽屉；无 ops 管理员只读（控件禁用且无保存按钮）
    run(OA, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OA, "top").innerHTML.includes("auto-ops-"), "普通用户首页顶栏不应看到自动运维入口");
    const hFleetUser = page(OA, "#/hosts/scm");
    ok(!hFleetUser.includes("fleet-auto-ops") && !hFleetUser.includes("auto-ops-"), "普通用户组内页不应看到自动运维入口");
    page(OA, "#/hosts/scm/auto");
    ok(run(OA, "DKEY === null"), "普通用户访问 #/hosts/scm/auto 不应打开自动运维抽屉");
    run(OA, 'ME = {name: "boss", admin: true, ops: false, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OA, "top").innerHTML.includes("auto-ops-home"), "无 ops 权限管理员首页顶栏不应看到自动运维跳转入口");
    const hNoOps = page(OA, "#/hosts/scm");
    has(hNoOps, 'id="fleet-more"', "无 ops 权限管理员组内页应保留「更多 ▾」菜单");
    has(run(OA, '(() => { POP = {k: "menu:scm-more", id: ""}; const s = scmMoreMenu(); POP = null; return s; })()'), 'id="auto-ops-fleet"', "无 ops 权限管理员「更多 ▾」内应保留自动运维只读入口");
    const dNoOps = drw(OA, "#/hosts/scm/auto");
    has(dNoOps, 'id="fleet-auto-ops"', "无 ops 权限管理员可只读打开自动运维抽屉");
    ok(!dNoOps.includes("data-acsave") && !dNoOps.includes("data-gdsave"), "无 ops 权限管理员不应看到保存按钮");
    ok(run(OA, "autoPayload() === null && gdPayload() === null"), "无 ops 权限管理员不能产出保存 payload");

    checkAutoOpsCss(ok, has, fs, path);
  });

  t("overview", "#326 窗口内暂未自动续租原因卡片与主机概况条展示", () => {
    const OV_UX = structuredClone(OV);
    const s0 = OV_UX.fleet.servers[0];
    const m0 = OV_UX.fleet.mine[0];
    const s1 = OV_UX.fleet.servers[1];
    OV_UX.fleet.ops.auto_renew = {
      enabled: true, window_h: 24, force_warn_min: 60, force_renew_min: 30, ignore_mine_lw: false,
      skip: s1 ? {[s1.id]: {lease_end: s1.lease_end, by: "boss", t: OV_UX.generated - 60}} : {},
      tried: {},
      blocked: {
        [s0.id]: "本地盘写入 4.2 GiB",
        ...(m0 ? {[m0.id]: "在跑任务（train）"} : {}),
        ...(s1 ? {[s1.id]: "平台未登录"} : {}),
      },
    };
    const OUX = ovCtx(OV_UX, RR, "#/hosts/scm");
    run(OUX, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hFleet = el(OUX, "view").innerHTML;
    clean(hFleet, "fleet blocked line");
    has(hFleet, "暂未自动续租：本地盘写入 4.2 GiB；若未空出将于到期前 30 分钟强续", "组内服务器卡片应展示暂未自动续租原因与强续时间");
    if (m0) has(hFleet, "暂未自动续租：在跑任务（train）；若未空出将于到期前 30 分钟强续", "自用主机卡片应展示暂未自动续租原因");
    if (s1) ok(!hFleet.includes("暂未自动续租：平台未登录"), "已标本期不续的主机卡片不应展示暂未自动续租提示");

    // 自用主机页概况条也应展示原因
    if (m0) {
      const hHost = page(OUX, `#/host/${encodeURIComponent(m0.id)}`);
      clean(hHost, "host strip blocked line");
      has(hHost, "暂未自动续租：在跑任务（train）；若未空出将于到期前 30 分钟强续", "主机页概况条应展示暂未自动续租原因");
    }

    // force_renew_min === 0 时不写强续尾巴
    run(OUX, 'OPS = {...fops(), t: D.generated + 20, auto_renew: {...fops().auto_renew, force_renew_min: 0}};');
    const hNoForce = page(OUX, "#/hosts/scm");
    has(hNoForce, "暂未自动续租：本地盘写入 4.2 GiB", "force_renew_min 为 0 时仍应展示未触发原因");
    ok(!hNoForce.includes("将于到期前 0 分钟强续"), "force_renew_min 为 0 时不应出现强续尾巴");

    // 英文视图 tail 与原因渲染
    if (m0) {
      run(OUX, `ME = {...ME, resolved_lang: "en"}; OPS = {...fops(), t: D.generated + 30, auto_renew: {...fops().auto_renew, force_renew_min: 30, blocked: {...fops().auto_renew.blocked, ${JSON.stringify(m0.id)}: "16 running job(s), 1 expected past expiry (j7)"}}};`);
      const enTxt = run(OUX, `autoRenewBlockText(${JSON.stringify({id: m0.id, lease_end: m0.lease_end})})`);
      has(enTxt, "Auto-renew paused: 16 running job(s), 1 expected past expiry (j7); if still busy, force-renews 30 min before expiry", "英文视图应展示自然英文阻断提示与强续尾句");
    }
  });

  t("overview", "#437 算力池页可视化改版（全池水位条 + 实体 GPU 卡槽矩阵 + 共享队列统计 + 池外候选条 + 普通用户隐私隔离）", () => {
    // 构造多形态算力池快照：单池含 2 卡主机（在跑 + 外部进程）、4 卡全忙主机（带 until 预计空出）、8 卡主机、无 GPU 主机、离线主机、池外常驻主机
    const S = JSON.parse(JSON.stringify(OV));
    const hA = S.hosts[0];
    hA.pool_id = "shared"; hA.pool_label = "共有算力池";
    // 4 卡全忙主机（含他人项目 proj-other，用于检验普通用户隐私脱敏）
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    const h4 = {
      id: "srv-4g", label: "srv-4g（4卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {gpus: [0, 1, 2, 3].map(i => mkGpu(i, "GPU-4G", "NVIDIA A100-SXM4-80GB", 60000, 81920, 92))},
        running: [
          {project: "proj-a", name: "alpha_4g_0", gpus: ["GPU-4G-0"], hold: false, t0: NOW - 1800, est_min: 60},
          {project: "proj-secret", name: "secret_job_1", gpus: ["GPU-4G-1", "GPU-4G-2"], hold: false, t0: NOW - 1200, est_min: 90},
          {project: "proj-b", name: "beta_4g_3", gpus: ["GPU-4G-3"], hold: false, t0: NOW - 600, est_min: 45},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [0, 1, 2, 3].map(i => ({i, now: 92, m10: 90, h1: 88, cov: 3600})),
    };
    const h8 = {
      id: "srv-8g", label: "srv-8g（8卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {gpus: [0, 1, 2, 3, 4, 5, 6, 7].map(i => mkGpu(i, "GPU-8G", "NVIDIA H100 80GB HBM3", i < 2 ? 40000 : 800, 81920, i < 2 ? 80 : 0))},
        running: [{project: "proj-a", name: "alpha_h100", gpus: ["GPU-8G-0", "GPU-8G-1"], hold: false, t0: NOW - 600, est_min: 30}],
        external: [], gpu_procs: [{uuid: "GPU-8G-2", owner: "keepalive", mb: 700, comm: "python"}], queues: [], waiting: [], overrides: [],
      },
      busy: [],
    };
    const h0 = {
      id: "srv-cpu", label: "srv-cpu（无卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {t: NOW - 5, info: {gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
      busy: [],
    };
    const hOut = {
      id: "srv-free-cand", label: "srv-free-cand（未入池）", pool_id: null, pool_label: null,
      worker_up: true, error: null, ephemeral: false, borrow: null, standalone: false,
      status: {t: NOW - 5, info: {gpus: [mkGpu(0, "GPU-C", "NVIDIA RTX A6000", 0, 46068, 0)]}, running: [], external: [], gpu_procs: []},
    };
    S.hosts.push(h4, h8, h0, hOut);
    S.colors["proj-secret"] = "#22aa88";
    S.pool.pools[0].online = 4; S.pool.pools[0].total = 5; S.pool.pools[0].gpus = 14; S.pool.pools[0].free_gpus = 6;
    S.pool.pools[0].hosts = [
      S.pool.pools[0].hosts[0],
      {id: "srv-4g", label: h4.label, online: true, returned: false, drain: false, deadline: false, gpus: 4, free_gpus: 0, running: 3, queued: 2, until: NOW + 18 * 60, lease_end: h4.lease_end},
      {id: "srv-8g", label: h8.label, online: true, returned: false, drain: false, deadline: false, gpus: 8, free_gpus: 6, running: 1, queued: 0, until: null, lease_end: null},
      {id: "srv-cpu", label: h0.label, online: true, returned: false, drain: true, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null},
      {id: "srv-off-p", label: "srv-off-p（离线）", online: false, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null},
    ];

    // 1. 管理员视角：完整水位条、机架卡与卡槽矩阵、until 空出时间、共享队列统计与池外候选条，且无旧表格类名
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#437 管理员算力池页");
    ok(!hAdmin.includes("phstbl") && !hAdmin.includes("plistbl"), "算力池页不应再渲染旧 .phstbl / .plistbl 表格");
    has(hAdmin, 'class="bar pool-own-bar pool-slim-bar"', "池顶应复用 segBar 渲染 8px 极薄全池卡位条");
    has(hAdmin, 'class="bar pres-bar"', "左栏应复用 segBar 渲染紧凑资源水位条");
    has(hAdmin, 'class="pool-ws-grid"', "算力池工作区应渲染宽屏双栏网格");
    has(hAdmin, 'class="pracks"', "池内主机应渲染自适应机架卡网格");
    has(hAdmin, 'data-go="#/host-drw/srv-4g"', "机架卡应支持整卡点击就地打开主机抽屉");
    has(hAdmin, 'class="pcand-chip" href="#/host-drw/srv-free-cand" data-drw="#/host-drw/srv-free-cand"', "池外常驻主机 chip 应打开就地主机抽屉");
    has(hAdmin, "A100 ×4", "机架卡头应展示 GPU 型号简写与卡数");
    has(hAdmin, "H100 ×8", "8 卡机架卡应展示 H100 ×8");
    has(hAdmin, "忙约 18 分钟", "全忙且有 until 的主机应明确展示整机预计忙至时长");
    has(tips(hAdmin), "整机预计忙至：", "until 悬停应写明整机预计忙至口径（含在跑与排队推演）");
    has(hAdmin, 'class="bar ps-bar"', "卡槽显存微条必须复用 segBar（class=bar ps-bar）");
    ok(!hAdmin.includes('<span class="ps-bar">'), "卡槽显存微条不得手写平行 .ps-bar DOM");
    has(hAdmin, 'class="pslots c4"', "4 卡主机应使用 2x2 矩阵类 .c4");
    has(hAdmin, 'class="pslots c8"', "8 卡主机应使用 4 列矩阵类 .c8");
    has(hAdmin, 'class="pslot run"', "在跑卡应渲染 .pslot.run");
    has(hAdmin, 'class="pslot free"', "空闲卡应渲染 .pslot.free");
    has(hAdmin, 'class="pslot ext"', "外部/占位卡应渲染 .pslot.ext");
    has(hAdmin, "无 GPU（仅 CPU）", "无 GPU 主机应优雅展示无 GPU 提示");
    has(hAdmin, "离线 · 暂不可调度", "离线主机应优雅展示离线灰态");
    has(hAdmin, "他人占用", "#479 管理员看无 proj_meta 的非本人项目占卡保持中性回退");
    has(hAdmin, 'class="pslot other"', "#479 无 proj_meta 时看他人占卡槽使用中性 .pslot.other");
    ok(!hAdmin.includes("proj-secret") && !hAdmin.includes("secret_job_1"), "无 proj_meta 时不泄露他人项目名或任务名");
    // 1b. #550 管理员携带后端下发的 proj_meta + colors 时，公共/算力池页直接展示他人项目中文标题与所属人（不把他人项目塞进 D.projects）
    const S550 = JSON.parse(JSON.stringify(S));
    S550.colors["proj-secret"] = "#D85A30";
    S550.proj_meta = {
      "proj-a": {title: "项目 A", person: "OWNER"},
      "proj-secret": {title: "秘密视觉", person: "DJT"},
    };
    const A550 = accCtx(S550, ADMIN_ME);
    const hAdmin550 = page(A550, "#/pool");
    clean(hAdmin550, "#550 管理员携带 proj_meta 算力池页");
    has(hAdmin550, "DJT · 秘密视觉", "#550 管理员算力池页应直接显示他人项目的所属人与中文标题");
    has(tips(hAdmin550), "secret_job_1", "#550 管理员算力池页悬停应显示他人真实任务名");
    ok(!hAdmin.includes("pqlist") && !hAdmin.includes("待放"), "#671 PR4a：池页不再有待放清单流");
    has(hAdmin, "共享清单 1 条；认领中 srv-a 2 行；积压 3 行", "池卡写共享队列统计");
    has(hAdmin, 'class="dfold pool-cand pool-cand-inline"', "管理员应看到内嵌于工作区底部的池外候选资源轻量折叠条");
    has(hAdmin, "srv-free-cand", "池外候选条应列出未入池常驻主机");

    // 2. 普通池成员视角：他人项目（proj-secret、proj-b）严格脱敏为「他人占用」，不泄露他人项目/任务名，且隐藏池外候选条
    const SU = JSON.parse(JSON.stringify(S));
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#437 普通池成员算力池页");
    has(hUser, "他人占用", "普通用户看他人项目占卡应归为「他人占用」");
    has(hUser, 'class="pslot other"', "普通用户看他人占卡槽应使用柔和中性 .pslot.other");
    ok(!hUser.includes("proj-secret") && !hUser.includes("secret_job_1"), "普通用户页面与悬停绝不能泄露他人项目名或任务名");
    ok(!hUser.includes("pool-cand"), "普通用户不应看到管理员池外候选资源条");
  });

  t("overview", "#496 算力池页区分 GPU 与 CPU 占用：双水位条、卡槽算力/显存双微条、机架卡 CPU 栏与纯 CPU 任务脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    // 1. 混跑主机：1 张 GPU 被 proj-a 占用（算力 62%、显存 12/48G）+ 2 个纯 CPU 任务（1 个 proj-a、1 个他人匿名）
    const hMix = {
      id: "srv-mix", label: "srv-mix（混跑）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 24 * 3600,
      status: {
        t: NOW - 5,
        info: {
          cpu_quota: 17, nproc: 32, cpu_used: 8.2,
          gpus: [
            mkGpu(0, "GPU-M", "NVIDIA RTX A6000", 12288, 49152, 62),
            mkGpu(1, "GPU-M", "NVIDIA RTX A6000", 0, 49152, 0),
          ],
        },
        running: [
          {project: "proj-a", name: "alpha_gpu", gpus: ["GPU-M-0"], hold: false, t0: NOW - 1200, est_min: 40, use: {cores: 2.0}},
          {project: "proj-a", name: "alpha_cpu_prep", gpus: [], hold: false, t0: NOW - 600, est_min: 20, use: {cores: 3.1}},
          {project: "proj-secret", name: "secret_cpu_etl", gpus: [], hold: false, t0: NOW - 500, est_min: 30, use: {cores: 2.5}},
          {project: "proj-a", name: "hold_wait", gpus: [], hold: true, t0: NOW - 100},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 62, m10: 62, h1: 62, cov: 3600}, {i: 1, now: 0, m10: 0, h1: 0, cov: 3600}],
    };
    // 2. 纯 CPU 无卡主机：高核数超过配额，检验总宽 clamp 不溢出
    const hCpuOnly = {
      id: "srv-cpu-only", label: "srv-cpu-only（纯CPU）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 8, nproc: 16, cpu_used: 9.5, gpus: []},
        running: [
          {other: true, project: null, name: null, gpus: [], hold: false, t0: NOW - 300, use: {cores: 10.2}},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [],
    };
    // 3. 8 卡主机：检验 8 卡紧凑显存与算力双微条
    const h8 = {
      id: "srv-8c", label: "srv-8c（8卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 64, nproc: 128, cpu_used: 16.0, gpus: [0, 1, 2, 3, 4, 5, 6, 7].map(i => mkGpu(i, "GPU-8C", "NVIDIA H100 80GB HBM3", i === 0 ? 40960 : 0, 81920, i === 0 ? 75 : 0))},
        running: [{project: "proj-a", name: "alpha_h100_0", gpus: ["GPU-8C-0"], hold: false, t0: NOW - 300, use: {cores: 4.0}}],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 75, m10: 75, h1: 75, cov: 3600}],
    };
    S.hosts = [hMix, hCpuOnly, h8];
    S.pool.pools[0].online = 3; S.pool.pools[0].total = 3; S.pool.pools[0].gpus = 10; S.pool.pools[0].free_gpus = 8;
    S.pool.pools[0].hosts = [
      {id: "srv-mix", label: hMix.label, online: true, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 1, running: 3, queued: 1, until: null, lease_end: hMix.lease_end},
      {id: "srv-cpu-only", label: hCpuOnly.label, online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 1, queued: 0, until: null, lease_end: null},
      {id: "srv-8c", label: h8.label, online: true, returned: false, drain: false, deadline: false, gpus: 8, free_gpus: 7, running: 1, queued: 0, until: null, lease_end: null},
    ];

    // 管理员视角（LIVE 下仅本人项目可见，proj-secret 严格脱敏）
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#496 管理员算力池页");
    has(hAdmin, '<span class="pres-chip">算力 ', "左栏实时水位标题应标算力（GPU 利用率）");
    has(hAdmin, '<span class="pres-lbl">显存</span>', "左栏实时水位应有显存行");
    has(hAdmin, '<span class="pres-lbl">CPU</span>', "左栏实时水位应有 CPU 行");
    has(hAdmin, 'class="bar pres-bar"', "左栏实时水位应复用 segBar 渲染紧凑条");
    const resBox496 = (hAdmin.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(resBox496 && !resBox496.includes("data-tip="), "#1130/#1153 算力池紧凑资源水位区（pool-res-box）不再渲染悬停提示");
    has(tips(hAdmin), "CPU：8.2 / 17.0 核", "机架单机卡 CPU 悬停仍应保留核数明细");
    ok(!hAdmin.includes("系统与 GPU 任务"), "CPU 水位条不应再把 GPU 任务核数混进「系统与 GPU 任务」");
    has(hAdmin, 'class="bar ps-bar ps-bar-u"', "已占用 GPU 卡槽应渲染算力利用率微条");
    has(hAdmin, '<span class="ps-blbl">算</span>', "已占用 GPU 卡槽应标示算力微条");
    has(hAdmin, '<span class="ps-blbl">存</span>', "已占用 GPU 卡槽应标示显存微条");
    has(hAdmin, '<span class="ps-bval num">62%</span>', "已占用 GPU 卡槽应展示去保活算力百分比");
    has(hAdmin, '<span class="ps-bval num">12/48G</span>', "2/4 卡槽应展示显存已用/总量");
    has(hAdmin, '<span class="ps-bval num">40G</span>', "8 卡槽应紧凑展示显存用量避免压字");
    has(hAdmin, 'class="prc-cpu"', "在线机架卡应渲染紧凑 CPU 占用栏");
    has(hAdmin, 'class="bar prc-cpu-bar"', "机架卡 CPU 栏应复用 segBar");
    has(hAdmin, "8.2/17.0 核", "混跑主机应展示 CPU 已用/总核数");
    has(hAdmin, "他人纯 CPU ×1", "他人纯 CPU 任务在机架卡上应匿名显示");
    has(hAdmin, "GPU 1 · CPU 2 · 排队 1", "存在纯 CPU 任务时底部应明确区分 GPU 与 CPU 运行数");
    has(hAdmin, "GPU 1 · 排队 0", "无纯 CPU 任务但有 GPU 任务时底部保持紧凑");
    ok(!hAdmin.includes("proj-secret") && !hAdmin.includes("secret_cpu_etl"), "管理员算力池页与悬停不得泄露非本人纯 CPU 任务或项目名");
    // 总宽 clamp 核验：所有 bar-fill width 不得超过 100%
    for (const m of hAdmin.matchAll(/class="bar-fill" style="width:([\d.]+)%"/g)) {
      ok(parseFloat(m[1]) <= 100.0001, "进度条总宽溢出 100%：" + m[0]);
    }

    // 普通池成员视角：他人纯 CPU 任务严格脱敏零泄露
    const SU = JSON.parse(JSON.stringify(S));
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#496 普通池成员算力池页");
    has(hUser, '<span class="pres-lbl">CPU</span>', "普通成员应看到全池紧凑 CPU 水位条");
    has(hUser, "他人纯 CPU ×1", "普通成员应看到匿名他人纯 CPU 徽标");
    has(hUser, "他人占用", "普通成员悬停与图例中他人纯 CPU 应统一脱敏为他人占用");
    ok(!hUser.includes("proj-secret") && !hUser.includes("secret_cpu_etl"), "普通成员页面与悬停绝不能泄露他人纯 CPU 项目名或任务名");

    // 无 CPU 数据回退：在线主机无 cpu_quota / nproc 时不报错并优雅降级
    const SN = JSON.parse(JSON.stringify(S));
    SN.hosts = [{
      id: "srv-nocpu", label: "srv-nocpu", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {t: NOW - 5, info: {gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
      busy: [],
    }];
    SN.pool.pools[0].online = 1; SN.pool.pools[0].total = 1; SN.pool.pools[0].gpus = 0; SN.pool.pools[0].free_gpus = 0;
    SN.pool.pools[0].hosts = [{id: "srv-nocpu", label: "srv-nocpu", online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null}];
    const N = accCtx(SN, ADMIN_ME);
    const hNoCpu = page(N, "#/pool");
    clean(hNoCpu, "#496 无 CPU 数据回退");
    has(hNoCpu, "暂无 CPU 数据", "无 CPU 数据时池顶应优雅回退提示");
    has(hNoCpu, "运行 0 · 排队 0", "无任务时底部应保持运行 0 · 排队 0");
    ok(!hNoCpu.includes('class="prc-cpu"'), "无 CPU 配额/核数时单机架卡不渲染空 CPU 栏");

    // Codex P2 回归：1) 逐机归一化后再汇总全池 CPU；2) 尚未上报 cpu_used 的主机核数记为「待采集」而不计为空闲
    const SP = JSON.parse(JSON.stringify(S));
    SP.hosts = [
      {
        id: "srv-n1", label: "srv-n1", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {
          t: NOW - 5,
          info: {cpu_quota: 10, nproc: 10, cpu_used: 2.0, gpus: []},
          running: [{project: "proj-a", name: "alpha_burst", gpus: [], hold: false, t0: NOW - 60, use: {cores: 4.0}}],
          external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
        },
        busy: [],
      },
      {
        id: "srv-n2", label: "srv-n2", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {t: NOW - 5, info: {cpu_quota: 10, nproc: 10, cpu_used: 8.0, gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
        busy: [],
      },
      {
        id: "srv-n3", label: "srv-n3", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {t: NOW - 5, info: {cpu_quota: 10, nproc: 10, cpu_used: null, gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
        busy: [],
      },
    ];
    SP.pool.pools[0].online = 3; SP.pool.pools[0].total = 3; SP.pool.pools[0].gpus = 0; SP.pool.pools[0].free_gpus = 0;
    SP.pool.pools[0].hosts = SP.hosts.map(x => ({id: x.id, label: x.label, online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null}));
    const P = accCtx(SP, ADMIN_ME);
    const hNorm = page(P, "#/pool");
    clean(hNorm, "#496 逐机归一化与待采集核数回归");
    // srv-n1 归一化后纯 CPU 为 2.0 核（非 4.0），srv-n2 系统 8.0 核，srv-n3 10.0 核待采集 -> 已知空闲 10.0 / 30.0 核（非 20.0），bar-fill 总宽 = (2+8+10)/30 = 66.67%
    const wdNorm = run(P, `(() => {
      const p = D.pool.pools[0], hMap = new Map(D.hosts.map(x => [x.id, x]));
      const cMap = new Map(p.hosts.map(h => [h.id, poolCpuState(h, hMap.get(h.id))]));
      const wd = poolWaterData(p, hMap, cMap, new Map(), true);
      return {unk: wd.cpuUnknownTot, free: wd.cpuFree, tot: wd.cpuTot};
    })()`);
    ok(wdNorm.unk === 10 && wdNorm.free === 10 && wdNorm.tot === 30, "待采集/空闲核数应逐机归一化：" + JSON.stringify(wdNorm));
    has(hNorm, 'class="bar prc-cpu-bar empty-bar"', "单机暂无用量时 CPU 条应使用灰色空态");
    const cpuBarM = hNorm.match(/<span class="pres-lbl">CPU<\/span>[\s\S]*?class="bar-fill" style="width:([\d.]+)%"/);
    ok(cpuBarM && Math.abs(parseFloat(cpuBarM[1]) - (20 / 30 * 100)) < 0.2, "全池 CPU 条应先逐机归一化并含待采集段，实际宽：" + (cpuBarM?.[1] || "none"));
  });

  t("overview", "#548 算力池三行水位条：GPU 去保活利用率 + 显存同卡多项目实测拆分 + CPU 含 GPU 任务按项目拆核与脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    // 单台 2 卡机：
    // - GPU 0（80 GiB）：同卡多项目并发：proj-a 16 GiB、proj-b 24 GiB、他人匿名 other_job 20 GiB、外部进程 4 GiB，空闲 16 GiB；利用率 h1=80%
    // - GPU 1（80 GiB）：仅保活 1 GiB（去保活利用率 now=0, ka=85）；整机平均去保活利用率 = (80 + 0) / 2 = 40%
    // - CPU 32 核，实测已用 16.0 核：proj-a GPU 任务占 8.0 核，他人 GPU 任务占 6.0 核，系统与其他占 2.0 核，空闲 16.0 核
    const hShare = {
      id: "srv-share", label: "srv-share（同卡共享）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {
          cpu_quota: 32, nproc: 64, cpu_used: 16.0,
          gpus: [
            mkGpu(0, "GPU-SH", "NVIDIA A100-SXM4-80GB", 65536, 81920, 90),
            mkGpu(1, "GPU-SH", "NVIDIA A100-SXM4-80GB", 1024, 81920, 85),
          ],
        },
        running: [
          {project: "proj-a", name: "train", gpus: ["GPU-SH-0"], pid: 101, hold: false, t0: NOW - 1200, est_min: 60, use: {cores: 8.0, vram: 16384}},
          {project: "proj-b", name: "train", gpus: ["GPU-SH-0"], pid: 102, hold: false, t0: NOW - 900, est_min: 45, use: {cores: 3.0, vram: 24576}},
          {other: true, project: null, name: null, gpus: ["GPU-SH-0"], hold: false, t0: NOW - 600, use: {cores: 3.0, vram: 20480}},
        ],
        external: [],
        gpu_procs: [
          {uuid: "GPU-SH-0", owner: "job", project: "proj-a", job: "train", mb: 16384, pid: 101},
          {uuid: "GPU-SH-0", owner: "job", project: "proj-b", job: "train", mb: 24576, pid: 102},
          {uuid: "GPU-SH-0", owner: "other_job", mb: 20480},
          {uuid: "GPU-SH-0", owner: "other", mb: 4096},
          {uuid: "GPU-SH-1", owner: "keepalive", mb: 1024},
        ],
        queues: [],
        waiting: [
          {project: "proj-a", name: "alpha_wait", gpus: 1},
          {project: "proj-b", name: "beta_wait", gpus: 1},
        ],
        overrides: [],
      },
      busy: [
        {i: 0, now: 90, m10: 84, h1: 80, cov: 3600},
        {i: 1, now: 0, m10: 0, h1: 0, cov: 3600, ka: 85},
      ],
    };
    S.hosts = [hShare];
    S.proj_meta = {
      "proj-a": {title: "实验 A", person: "Alice"},
      "proj-b": {title: "实验 B", person: "Bob"},
    };
    S.pool.pools[0].online = 1; S.pool.pools[0].total = 1; S.pool.pools[0].gpus = 2; S.pool.pools[0].free_gpus = 1;
    S.pool.pools[0].hosts = [
      {id: "srv-share", label: hShare.label, online: true, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 1, running: 3, queued: 2, until: null, lease_end: hShare.lease_end, util: 40.0, vram_used_mb: 66560, vram_total_mb: 163840},
    ];

    // 1. 管理员（proj-a 与 proj-b 均可见）视角：同卡并发显存按项目/他人/外部/空闲精确拆分；去保活算力 40%；CPU 按全部任务拆核；卡槽多项目与机架卡项目摘要含归属人
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#548 管理员算力池三行水位条");
    has(hAdmin, '算力 <b class="num">42%</b>', "全池去保活 GPU 利用率应为近 10 分钟 42%（保活按 0 算，#665）");
    has(hAdmin, '<span class="pres-lbl">显存</span>', "应渲染紧凑显存分段行");
    has(hAdmin, '<span class="pres-lbl">CPU</span>', "应渲染紧凑 CPU 行");
    const resBox548 = (hAdmin.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(resBox548 && !resBox548.includes("data-tip="), "#1130/#1153 算力池紧凑资源水位区不再渲染悬停提示");
    has(tips(hAdmin), "CPU：16.0 / 32.0 核", "机架单机卡 CPU 悬停应保持正常");
    // 校验底层唯一聚合 poolWaterData 精确拆分（显存 16/24/20/5/95 GiB，CPU 8/3/3/2/16 核）
    const wd548 = run(A, `(() => {
      const p = D.pool.pools[0], hMap = new Map(D.hosts.map(x => [x.id, x]));
      const cMap = new Map(p.hosts.map(h => [h.id, poolCpuState(h, hMap.get(h.id))]));
      const mMap = new Map(p.hosts.map(h => [h.id, poolMemState(h, hMap.get(h.id))]));
      const wd = poolWaterData(p, hMap, cMap, mMap, true);
      return {
        paV: Math.round((wd.vramByProj.get("proj-a") || 0) / 1024),
        pbV: Math.round((wd.vramByProj.get("proj-b") || 0) / 1024),
        othV: Math.round(wd.vramOtherMb / 1024),
        extV: Math.round(wd.vramExtMb / 1024),
        freeV: Math.round(wd.vramFreeMb / 1024),
        paC: wd.cpuByProj.get("proj-a")?.barCores,
        pbC: wd.cpuByProj.get("proj-b")?.barCores,
        othC: wd.cpuOtherBarCores,
        sysC: wd.cpuSys,
        freeC: wd.cpuFree,
      };
    })()`);
    ok(wd548.paV === 16 && wd548.pbV === 24 && wd548.othV === 20 && wd548.extV === 5 && wd548.freeV === 95,
      "poolWaterData 显存拆分精确性：" + JSON.stringify(wd548));
    ok(wd548.paC === 8 && wd548.pbC === 3 && wd548.othC === 3 && wd548.sysC === 2 && wd548.freeC === 16,
      "poolWaterData CPU 拆分精确性：" + JSON.stringify(wd548));
    has(hAdmin, "65.0/160.0G<b>41%</b>", "显存紧凑行应显示已用/总量与占比");
    has(hAdmin, "16.0/32.0核<b>50%</b>", "CPU 紧凑行应显示已用/总核数与占比");
    has(hAdmin, "Alice · ", "带 proj_meta 时机架卡槽应展示项目归属人 Alice");
    has(hAdmin, "Bob · ", "带 proj_meta 时机架卡槽应展示项目归属人 Bob");
    ok(!hAdmin.includes("系统与 GPU 任务"), "不应残留旧的「系统与 GPU 任务」文案");
    // 机架卡：同卡多项目卡槽展示全部可见项目 + +他人，且已移除与卡槽重复的底部 .prc-projs 行（#1120）
    has(hAdmin, "+他人</span>", "同卡并跑他人任务时卡槽应标示 +他人");
    ok(!hAdmin.includes('class="prc-projs"'), "#1120 机架卡应移除与卡槽重复的底部项目摘要行");

    // 2. 普通池成员视角（仅 proj-a 可见，无 proj_meta）：proj-b 归入「他人占用」（显存 24+20=44.0 GiB，CPU 3+3=6.0 核），零泄露 proj-b
    const SU = JSON.parse(JSON.stringify(S));
    delete SU.proj_meta;
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    SU.hosts[0].status.waiting = SU.hosts[0].status.waiting.filter(w => w.project === "proj-a");
    if (SU.sched?.projects) SU.sched.projects = SU.sched.projects.filter(p => p.id === "proj-a");
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#548 普通池成员算力池三行水位条");
    const wd548u = run(U, `(() => {
      const p = D.pool.pools[0], hMap = new Map(D.hosts.map(x => [x.id, x]));
      const cMap = new Map(p.hosts.map(h => [h.id, poolCpuState(h, hMap.get(h.id))]));
      const mMap = new Map(p.hosts.map(h => [h.id, poolMemState(h, hMap.get(h.id))]));
      const wd = poolWaterData(p, hMap, cMap, mMap, false);
      return {paV: Math.round((wd.vramByProj.get("proj-a") || 0) / 1024), othV: Math.round(wd.vramOtherMb / 1024), paC: wd.cpuByProj.get("proj-a")?.barCores, othC: wd.cpuOtherBarCores};
    })()`);
    ok(wd548u.paV === 16 && wd548u.othV === 44 && wd548u.paC === 8 && wd548u.othC === 6,
      "普通成员 poolWaterData 脱敏拆分精确性：" + JSON.stringify(wd548u));
    ok(!hUser.includes('class="prc-projs"'), "#1120 普通成员机架卡亦不渲染冗余项目摘要行");
    ok(!hUser.includes("proj-b") && !hUser.includes("beta_s0") && !hUser.includes("Bob"), "普通成员页面与悬停绝不得泄露他人项目名、任务名或归属人");

    // 3. 老版本 worker（gpu_procs 无 project 字段、仅含同名 job="train" 且子进程 pid 不等于任务根 pid）兼容回归：不得把两项目全算给第一个项目
    const SL = JSON.parse(JSON.stringify(S));
    SL.hosts[0].status.gpu_procs = SL.hosts[0].status.gpu_procs.map(p => {
      const q = {...p};
      delete q.project;
      if (q.pid) q.pid += 9000;
      return q;
    });
    const L = accCtx(SL, ADMIN_ME);
    const hLegacy = page(L, "#/pool");
    clean(hLegacy, "#548 老 worker 同名跨项目显存分摊兼容");
    const wdLeg = run(L, `(() => {
      const p = D.pool.pools[0], hMap = new Map(D.hosts.map(x => [x.id, x]));
      const wd = poolWaterData(p, hMap, new Map(), new Map(), true);
      return {pa: Math.round((wd.vramByProj.get("proj-a") || 0) / 1024), pb: Math.round((wd.vramByProj.get("proj-b") || 0) / 1024)};
    })()`);
    ok(wdLeg.pa === 16 && wdLeg.pb === 24, "老 worker 无 project 时同名任务应按 use.vram 准确分摊 16/24 GiB：" + JSON.stringify(wdLeg));

    // 4. 缺少 D.hosts 主机详情（仅 p.hosts 摘要）的优雅降级：使用 h.util 与 h.vram_used_mb / h.vram_total_mb
    const SF = JSON.parse(JSON.stringify(SU));
    SF.hosts = [];
    const F = accCtx(SF, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hFall = page(F, "#/pool");
    clean(hFall, "#548 仅摘要降级算力池水位条");
    has(hFall, "40%</b>", "仅摘要降级时应复用 h.util 展示全池平均利用率");
    has(hFall, "65.0/160.0G<b>41%</b>", "仅摘要降级时应展示总显存与已用显存");
    const wdFall = run(F, "(() => { const wd = poolWaterData(D.pool.pools[0], new Map(), new Map(), new Map(), false); return {oth: Math.round(wd.vramOtherMb / 1024), free: Math.round(wd.vramFreeMb / 1024)}; })()");
    ok(wdFall.oth === 65 && wdFall.free === 95, "仅摘要降级时普通成员应把 vram_used_mb 归入他人占用：" + JSON.stringify(wdFall));
  });

  t("overview", "#662 算力池第四行内存水位：任务实测按项目 / 他人 + 系统与其他 + 页缓存 + 空闲，机架卡加内存栏，普通成员脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    // 单台池主机：内存上限 64 GiB，用量 40 GiB，收不回 30 GiB（页缓存 10 GiB）；
    // 在跑：proj-a 8.0 GiB、proj-b 6.0 GiB、他人匿名 4.0 GiB、占位任务 1.0 GiB（不计入项目）→ 系统与其他 = 30 − 18 = 12 GiB，空闲 24 GiB
    const hMem = {
      id: "srv-mem", label: "srv-mem（内存）", pool_id: "shared", pool_label: "共有算力池", worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 16, nproc: 32, cpu_used: 4.0, mem: {limit: 64.0, used: 40.0, anon: 30.0, src: "cgroup"},
          gpus: [{i: 0, uuid: "GPU-M-0", name: "NVIDIA A100-SXM4-80GB", used: 2048, total: 81920, free: 79872, util: 50}]},
        running: [
          {project: "proj-a", name: "train", gpus: ["GPU-M-0"], pid: 101, hold: false, t0: NOW - 1200, use: {cores: 1.0, ram: 8.0, vram: 1024}},
          {project: "proj-b", name: "prep", gpus: [], pid: 102, hold: false, t0: NOW - 900, use: {cores: 1.0, ram: 6.0}},
          {other: true, project: null, name: null, gpus: [], hold: false, t0: NOW - 600, use: {cores: 1.0, ram: 4.0}},
          {project: "proj-a", name: "_hold", gpus: [], hold: true, t0: NOW - 600, use: {cores: 0, ram: 1.0}},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 50, m10: 50, h1: 50, cov: 3600}],
    };
    S.hosts = [hMem];
    S.proj_meta = {"proj-a": {title: "实验 A", person: "Alice"}, "proj-b": {title: "实验 B", person: "Bob"}};
    Object.assign(S.pool.pools[0], {online: 1, total: 1, gpus: 1, free_gpus: 0});
    S.pool.pools[0].hosts = [{id: "srv-mem", label: hMem.label, online: true, returned: false, drain: false, deadline: false, gpus: 1, free_gpus: 0,
      running: 3, queued: 0, until: null, lease_end: hMem.lease_end, util: 50.0, vram_used_mb: 2048, vram_total_mb: 81920}];
    const memLeg = h => (h.match(/<div class="pool-leg pool-leg-mem">([\s\S]*?)<\/div><\/div><\/div>/) || [])[1] || "";

    // 1. 管理员：紧凑内存水位行 + poolMemState 唯一拆分精度（含机架卡内存栏）
    const A662 = accCtx(S, ADMIN_ME);
    const hAdmin = page(A662, "#/pool");
    clean(hAdmin, "#662 管理员算力池内存水位");
    has(hAdmin, '<span class="pres-lbl">内存</span>', "左栏紧凑水位应有内存行");
    has(hAdmin, 'class="bar pres-bar"', "内存行应复用 segBar 细条");
    has(hAdmin, "40.0/64.0G<b>63%</b>", "内存紧凑行应显示已用/上限与占比");
    const mA = run(A662, "(() => { const m = poolMemState(D.pool.pools[0].hosts[0], D.hosts[0]); return {pa: m.byProj.get('proj-a'), pb: m.byProj.get('proj-b'), oth: m.otherRam, sys: m.sys, cache: m.cache, free: m.free}; })()");
    ok(mA.pa === 8 && mA.pb === 6 && mA.oth === 4 && mA.sys === 12 && mA.cache === 10 && mA.free === 24, "管理员内存拆分不对：" + JSON.stringify(mA));
    const resBoxA = (hAdmin.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(resBoxA && !resBoxA.includes("data-tip="), "#1130/#1153 算力池资源水位区（pool-res-box）不得再输出任何悬停提示");
    has(tips(hAdmin), "内存：40.0 / 64.0 GiB（收不回 30.0），空闲 24.0 GiB", "机架单机卡内存悬停应保持正常");
    has(tips(hAdmin), "CPU：4.0 / 16.0 核", "机架单机卡 CPU 悬停应保持正常");
    has(hAdmin, '<span class="prc-cpu-lbl">内存</span>', "机架卡应有内存栏");
    has(hAdmin, '<span class="prc-cpu-val num">40.0/64.0 G</span>', "机架卡内存栏右侧写已用/上限");
    // 与主机页同一拆分：memParts 是唯一实现
    const mp = run(A662, "memParts({limit: 64, used: 40, anon: 30}, 18)");
    ok(mp.sys === 12 && mp.cache === 10 && mp.free === 24 && mp.jobCap === 18, "memParts 拆分不对：" + JSON.stringify(mp));

    // 2. 普通成员（只见 proj-a）：proj-b 与匿名任务合为他人占用 10.0 GiB，零泄露
    const SU = JSON.parse(JSON.stringify(S));
    delete SU.proj_meta;
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    if (SU.sched?.projects) SU.sched.projects = SU.sched.projects.filter(p => p.id === "proj-a");
    delete SU.pool.pools[0].members;
    const U662 = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U662, "#/pool");
    clean(hUser, "#662 普通成员算力池内存水位");
    const mU = run(U662, "(() => { const m = poolMemState(D.pool.pools[0].hosts[0], D.hosts[0]); return {pa: m.byProj.get('proj-a'), oth: m.otherRam}; })()");
    ok(mU.pa === 8 && mU.oth === 10, "普通成员内存脱敏拆分不对：" + JSON.stringify(mU));
    const resBoxU = (hUser.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(resBoxU && !resBoxU.includes("data-tip="), "#1130/#1153 普通用户算力池资源水位区（pool-res-box）不得再输出任何悬停提示");
    ok(!hUser.includes("proj-b") && !hUser.includes("Bob") && !hUser.includes("prep"), "普通成员不得看到他人项目、归属人或任务名");

    // 3. 任务实测合计超过收不回（采样时差）：按比例压回，系统与其他为 0，各段之和不超过上限
    const SO = JSON.parse(JSON.stringify(S));
    SO.hosts[0].status.info.mem = {limit: 64.0, used: 12.0, anon: 9.0, src: "cgroup"};
    const AO662 = accCtx(SO, ADMIN_ME);
    const hOver = page(AO662, "#/pool");
    clean(hOver, "#662 任务合计超过收不回");
    const mO = run(AO662, "(() => { const m = poolMemState(D.pool.pools[0].hosts[0], D.hosts[0]); return {pa: m.byProj.get('proj-a'), pb: m.byProj.get('proj-b'), oth: m.otherRam, sys: m.sys}; })()");
    ok(mO.pa === 4 && mO.pb === 3 && mO.oth === 2 && mO.sys === 0, "压回后内存拆分不对：" + JSON.stringify(mO));

    // 4. 主机没上报内存：内存行写暂无，机架卡不画内存栏
    const SN = JSON.parse(JSON.stringify(S));
    delete SN.hosts[0].status.info.mem;
    const hNo = page(accCtx(SN, ADMIN_ME), "#/pool");
    clean(hNo, "#662 无内存数据");
    has(hNo, "暂无内存数据", "没有内存数据时内存行写暂无");
    ok(!hNo.includes('<span class="prc-cpu-lbl">内存</span>'), "没有内存数据时机架卡不画内存栏");
  });

  ta("overview", "#1102 平台已停状态标识、池配额不假满、一键移除登记与清理过期拉起报错", async () => {
    // 1. 默认合成快照含已停组内机 srv-i：卡片标「平台已停」、池头注「不含已停 1 台」、告警条与抽屉均提供「移除登记」
    const calls = [];
    const mkFetch = () => (u, opt) => {
      if (u === "fleet/op/remove") {
        const b = JSON.parse(opt.body);
        calls.push([u, b]);
        return Promise.resolve({ok: true, json: async () => ({
          ...OV.fleet.ops, t: NOW + 10,
          platform: {...OV.fleet.ops.platform, stopped: [], stopped_evidence: {}, issues: ["PERSON4 的作业在平台上找不到"]},
        })});
      }
      return Promise.resolve({ok: true, json: async () => ({})});
    };
    const A = mkCtx(ovSrc, OV, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    run(A, 'collectNow = async () => { render(false); };');
    const hScm = page(A, "#/hosts/scm");
    clean(hScm, "#1102 scm page");
    has(hScm, ">平台已停</span>", "已停机卡片应展示「平台已停」标签");
    has(hScm, "不含已停 1 台", "池分组标题应注明不含已停台数");
    has(hScm, 'data-fop="rmstopped-pick" data-id="srv-i" data-place="al"', "告警条应提供「移除登记」按钮");
    ok(!run(A, 'fleetAlerts().some(m => m.includes("srv-i") && m.includes("掉线"))'), "已确认平台停机不重复报普通掉线告警");

    // 2. 详情抽屉提供「移除登记」而非逼点「关机」，点确认后调用 POST fleet/op/remove 并立即移除卡片关闭抽屉
    const hDrw = drw(A, "#/hosts/scm/srv/srv-i");
    clean(hDrw, "#1102 srv-i drawer");
    const hDrwMore = run(A, '(() => { POP = {k: "menu:srv-more", id: "srv-i"}; const s = srvDrawer("srv-i"); POP = null; return s; })()');
    has(hDrwMore, 'data-fop="rmstopped-pick" data-id="srv-i" data-place="drw"', "详情抽屉「更多 ▾」应显示「移除登记」项");
    ok(!hDrwMore.includes('data-fop="offpick" data-id="srv-i"'), "可移除的已停机抽屉不逼用户点「关机」");
    await run(A, 'fopAct("rmstopped-pick", {ids: ["srv-i"], place: "drw"})');
    const hPop = el(A, "drwp").innerHTML;
    has(hPop, "确认移除登记");
    has(hPop, "开机模板");
    has(hPop, "历史用量曲线");
    await run(A, 'fopAct("rmstopped-go", {ids: ["srv-i"]})');
    ok(calls.some(([u, b]) => u === "fleet/op/remove" && b?.id === "srv-i"), "应提交 POST fleet/op/remove");
    ok(!run(A, 'D.fleet.servers.some(s => s.id === "srv-i")'), "移除后 srv-i 应立即从视图消失");
    ok(!run(A, "DKEY"), "移除当前查看的服务器后应自动收起抽屉");

    // 3. 公用池上限 2 卡、1 台在跑 + 2 台已停 -> 不应误标「已满」，「+ 开新的」可用
    const OV_Q = structuredClone(OV);
    OV_Q.fleet.quota = {...OV.fleet.quota, public: 1, public_servers: 1, public_stopped: 2, public_max: 2};
    const AQ = accCtx(OV_Q, ADMIN_ME, "#/hosts/scm");
    const hQ = page(AQ, "#/hosts/scm");
    has(hQ, "公用池已占 1 / 2 卡（1 台，全组，不含已停 2 台）");
    has(hQ, "还能开 1 卡；端口自动挑", "公用池因排除已停旧登记应可继续开新");

    // 4. 非管理员与无 ops 公网管理员不得看到「移除登记」
    const PUB = accCtx(OV, {...ADMIN_ME, ops: false, entry: "public"}, "#/hosts/scm");
    ok(!page(PUB, "#/hosts/scm").includes("rmstopped-pick"), "无 ops 许可管理员不得看到「移除登记」");
    ok(!drw(PUB, "#/hosts/scm/srv/srv-i").includes("rmstopped-pick"), "无 ops 许可管理员抽屉不得看到「移除登记」");

    // 5. 自动拉起过期报错清理：手动 skip 或「平台已停且未开自动拉起」隐藏提交前失败，
    // 但与后端 _is_submit_hard_tripped 同源的硬熔断（含 submit_sent=true 与缺 submit_sent 的旧格式 ok=false）必须保留提醒
    const OV_AR = structuredClone(OV);
    OV_AR.fleet.ops.auto_recover = {
      enabled: false, down_min: 3, cool_min: 30,
      skip: {"srv-e": {by: "boss", t: NOW}, "srv-d": {by: "boss", t: NOW}, "srv-g": {by: "boss", t: NOW}},
      tried: {
        "srv-e": {ok: false, submit_sent: false, hard_tripped: false, err: "平台作业列表截断"},
        "srv-i": {ok: false, submit_sent: false, hard_tripped: false, err: "公用池已占满"},
        "srv-d": {ok: false, submit_sent: true, hard_tripped: true, phase: "uncertain", err: "轮询超时"},
        "srv-g": {ok: false, err: "旧格式未确认故障"},
        "srv-h": {ok: false, submit_sent: false, err: "活跃失败需提醒"},
      },
      retry: {"srv-e": {kind: "pool_full", pool_attempts: 2, next_at: NOW + 120}},
      cooldown: {"srv-e": {until: NOW + 300, reason: "冷却中"}},
    };
    const AR = accCtx(OV_AR, ADMIN_ME, "#/hosts/scm");
    ok(run(AR, 'autoRecoverStatusText(srvById("srv-e")) === ""'), "手动不自动拉起应隐藏提交前失败与候补提示");
    ok(run(AR, 'autoRecoverStatusText(srvById("srv-i")) === ""'), "平台已停且未开自动拉起应隐藏提交前失败提示");
    has(run(AR, 'autoRecoverStatusText(srvById("srv-d"))'), "已自动停用（阻止重复开机）", "真 submit_sent 自动停用在 skip 下仍应提醒");
    has(run(AR, 'autoRecoverStatusText(srvById("srv-g"))'), "已自动停用（阻止重复开机）", "旧格式缺 submit_sent 的 ok=false 在 skip 下应按保守自动停用提醒");
    // 平台已停 + 未开自动拉起 + 旧格式缺 submit_sent 的 ok=false 也应保留自动停用提醒
    run(AR, 'D.fleet.ops.auto_recover.tried["srv-i"] = {ok: false, err: "旧格式未确认"};');
    has(run(AR, 'autoRecoverStatusText(srvById("srv-i"))'), "已自动停用（阻止重复开机）", "平台已停且遇旧格式缺 submit_sent 的 ok=false 应保留自动停用提醒");
    has(run(AR, 'autoRecoverStatusText(srvById("srv-h"))'), "自动拉起已停止：活跃失败需提醒", "未 skip 的活跃失败仍应展示");
  });

  registerStandaloneHosts(ctx, makeStandaloneHostsSetup(ctx));
  registerFleetGrab(ctx);
  registerRecoverPolicy(ctx);
  registerGuiSimplificationA(ctx);

  t("fleet", "#1749 PR-2 AMD ROCm 主机展示、缺值/缺 CLI/旧卡表与异构池卡型筛选（展示层隔离、重置、切池与权限清理）", () => {
    const fs = require("fs"), path = require("path");
    const css = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(css, ".pool-gf-bar {", "缺异构池筛选条样式");
    has(css, ".pool-gpu-seg { flex-wrap: wrap; max-width: 100%; }", "筛选分段胶囊在窄屏应允许换行防溢出");

    const base = JSON.parse(JSON.stringify(OV));
    const mkHost = (id, label, gpus, extra = {}) => ({
      ...JSON.parse(JSON.stringify(base.hosts[0])),
      id, label, pool_id: extra.pool_id ?? "het", worker_up: true, error: null, busy: [], series: [],
      status: {
        ...JSON.parse(JSON.stringify(base.hosts[0].status)),
        host: id, running: [], external: [], waiting: [], gpu_procs: [],
        ...(extra.gpu_procs_ok !== undefined ? {gpu_procs_ok: extra.gpu_procs_ok} : {gpu_procs_ok: true}),
        info: {
          os: "linux", nproc: 32, cpu_used: 2, cpu_quota: 32, mem: {used: 16, limit: 128},
          gpus,
          ...(extra.info || {}),
        },
        room: {ram: 100, cpu: 28, gpus: Object.fromEntries(gpus.map(g => [g.uuid, g.free ?? 0]))},
      },
      ...(extra.host || {}),
    });

    const hNv = mkHost("nv-1", "NV-A100", [
      {i: 0, uuid: "nv-g0", name: "NVIDIA A100-SXM4-80GB", total: 81920, used: 10240, free: 71680, util: 50},
      {i: 1, uuid: "nv-g1", name: "NVIDIA A100-SXM4-40GB", total: 40960, used: 0, free: 40960, util: 0},
    ]);
    const hAmd = mkHost("amd-1", "AMD-MI300X", [
      {i: 0, uuid: "amd-g0", name: "AMD Instinct MI300X", backend: "rocm", total: 196608, used: 8192, free: 188416, util: null},
      {i: 1, uuid: "amd-g1", name: "AMD Instinct MI300A", backend: "rocm", total: 131072, used: 0, free: 131072, util: null},
    ], {info: {gpu_backend: "rocm"}});
    const hMissingCli = mkHost("amd-miss", "AMD-缺CLI", [], {
      info: {gpu_backend: "rocm", gpu_error: "cli_missing", gpus_stale: true},
      gpu_procs_ok: false, pool_id: null,
    });
    const hStale = mkHost("amd-stale", "AMD-旧卡表", [
      {i: 0, uuid: "st-g0", name: "AMD Instinct MI250X", backend: "rocm", total: 131072, used: 4096, free: 126976, util: null},
    ], {info: {gpu_backend: "rocm", gpus_stale: true, gpu_error: "timeout"}, gpu_procs_ok: false, pool_id: null});
    const hSame = mkHost("nv-2", "NV-同构", [
      {i: 0, uuid: "nv2-g0", name: "NVIDIA A100-SXM4-80GB", total: 81920, used: 0, free: 81920, util: 0},
    ], {pool_id: "homo"});

    const snap = {
      ...base,
      hosts: [hNv, hAmd, hMissingCli, hStale, hSame],
      pool: {
        pools: [
          {
            id: "het", host_id: "pool:het", label: "异构混池", exclusive: true, online: 2, total: 2, gpus: 4, free_gpus: 4,
            running: 0, queued: 0, members: ["alice"], shares: [{user: "alice", name: "Alice", weight: 1, pct: 100}],
            hosts: [
              {id: "nv-1", label: "NV-A100", online: true, gpus: 2, free_gpus: 2, running: 0, queued: 0},
              {id: "amd-1", label: "AMD-MI300X", online: true, gpus: 2, free_gpus: 2, running: 0, queued: 0},
            ],
            gpu_models: [
              {name: "NVIDIA A100-SXM4-80GB", total_mb: 81920, count: 1},
              {name: "NVIDIA A100-SXM4-40GB", total_mb: 40960, count: 1},
              {name: "AMD Instinct MI300X", total_mb: 196608, count: 1},
              {name: "AMD Instinct MI300A", total_mb: 131072, count: 1},
            ],
          },
          {
            id: "homo", host_id: "pool:homo", label: "同构池", exclusive: true, online: 1, total: 1, gpus: 1, free_gpus: 1,
            running: 0, queued: 0, members: ["alice"], shares: [{user: "alice", name: "Alice", weight: 1, pct: 100}],
            hosts: [{id: "nv-2", label: "NV-同构", online: true, gpus: 1, free_gpus: 1, running: 0, queued: 0}],
          },
        ],
      },
    };
    const A = accCtx(snap, ADMIN_ME, "#/pool/public/het");

    // 1. AMD 主机卡、紧凑行、resCard 与 hostNowSec 展示
    const amdCard = run(A, 'hostCard(D.hosts.find(x => x.id === "amd-1"), {mode: "wall"})');
    const amdCompact = run(A, 'hostCompactRow(D.hosts.find(x => x.id === "amd-1"))');
    const amdRes = run(A, 'resCard(D.hosts.find(x => x.id === "amd-1"))');
    const amdNow = run(A, 'hostNowSec(D.hosts.find(x => x.id === "amd-1"))');
    has(amdCard, ">ROCm<"); has(amdCompact, ">ROCm<");
    has(amdRes, "利用率暂不可用"); ok(!amdRes.includes("width:0%"), "util=null 不应画假 0% 进度条");
    has(amdNow, "利用率暂不可用"); has(amdNow, "ROCm");
    has(amdCard, '<span class="mut">利用</span> <b>—</b>', "缺利用率的主机卡应显示利用 —");
    ok(!/利用[^<]*<b>\s*0%\s*<\/b>|利用\s*0%/.test(amdCard) && !amdNow.includes("<b>0%</b>"), "缺利用率不得显示假 0%");

    const missCard = run(A, 'hostCard(D.hosts.find(x => x.id === "amd-miss"), {mode: "wall"})');
    const missCompact = run(A, 'hostCompactRow(D.hosts.find(x => x.id === "amd-miss"))');
    const missRes = run(A, 'resCard(D.hosts.find(x => x.id === "amd-miss"))');
    for (const frag of [missCard, missCompact, missRes]) {
      ok(!frag.includes("无 GPU（仅 CPU）"), "首轮缺 CLI 的 AMD 机不得显示为纯 CPU");
      has(frag, "ROCm");
    }
    has(missCard, "未找到 amd-smi");

    const staleCard = run(A, 'hostCard(D.hosts.find(x => x.id === "amd-stale"), {mode: "wall"})');
    has(staleCard, "上次采样"); has(staleCard, "超时");

    // 2. 异构池（4 卡型：区分 40G/80G 与 MI300A/MI300X）筛选、高亮、重置、保持总计不变
    run(A, 'poolRacksSetOpen("het", true)');
    const pFull = page(A, "#/pool/public/het");
    has(pFull, 'class="seg pool-gpu-seg"');
    ok(!/<select\b/i.test(pFull), "异构池筛选禁用原生 <select>");
    has(pFull, "A100 80G"); has(pFull, "A100 40G"); has(pFull, "MI300X 192G · ROCm"); has(pFull, "MI300A 128G · ROCm");
    has(pFull, "在线 2/2 台 · 共 4 卡 · 空 4 卡");

    run(A, 'poolSetGpuFilter("het", "rocm|AMD Instinct MI300X|192")');
    const pFilt = el(A, "view").innerHTML;
    has(pFilt, "AMD-MI300X"); ok(!pFilt.includes("NV-A100"), "筛选 MI300X 后不应显示仅含 NVIDIA 的主机");
    has(pFilt, "显示 1/2 台"); has(pFilt, "匹配 1/2"); has(pFilt, "pslot free match"); has(pFilt, "pslot free dim");
    has(pFilt, "在线 2/2 台 · 共 4 卡 · 空 4 卡", "筛选后池级总计须保持原范围");
    has(pFilt, "重置筛选");

    // 重置筛选恢复全量主机
    run(A, 'poolSetGpuFilter("het", "")');
    const pReset = el(A, "view").innerHTML;
    has(pReset, "NV-A100"); has(pReset, "AMD-MI300X");

    // 切池到同构池自动清理筛选且隐藏筛选条
    run(A, 'poolSetGpuFilter("het", "rocm|AMD Instinct MI300X|192")');
    const pHomo = page(A, "#/pool/public/homo");
    ok(!pHomo.includes("pool-gf-bar"), "单卡型同构池不得渲染卡型筛选条");
    ok(run(A, 'Object.keys(POOL_GPU_FILTERS).length === 0'), "切池后应清理旧池筛选状态");

    // 3. ≥9 卡型复用 filterMenu 且带搜索框（无原生 <select>）
    const manySnap = JSON.parse(JSON.stringify(snap));
    const manyGpus = Array.from({length: 9}, (_, i) => ({
      i, uuid: `m-${i}`, name: i < 5 ? `AMD Instinct MI30${i}X` : `NVIDIA RTX 409${i}`,
      backend: i < 5 ? "rocm" : undefined, total: 24576 + i * 8192, used: 0, free: 24576 + i * 8192, util: null,
    }));
    manySnap.hosts = [mkHost("many-1", "ManyGPU", manyGpus, {pool_id: "many"})];
    manySnap.pool = {pools: [{
      id: "many", host_id: "pool:many", label: "多型号池", exclusive: true, online: 1, total: 1, gpus: 9, free_gpus: 9,
      running: 0, queued: 0, hosts: [{id: "many-1", label: "ManyGPU", online: true, gpus: 9, free_gpus: 9, running: 0, queued: 0}],
    }]};
    const M = accCtx(manySnap, ADMIN_ME, "#/pool/public/many");
    run(M, 'poolRacksSetOpen("many", true); popToggle("menu:fm:poolgf:many", "", {route: location.hash}); render(false)');
    const pMany = el(M, "view").innerHTML;
    ok(!/<select\b/i.test(pMany), "≥6 卡型筛选必须复用 filterMenu，禁用原生 <select>");
    has(pMany, 'data-fmenu="poolgf:many"'); has(pMany, 'data-fmq="poolgf:many"', ">8 卡型时 filterMenu 应带搜索框");

    // 4. 权限变化清理与纯池成员/个人共享访客隔离
    run(A, 'poolRacksSetOpen("het", true)');
    page(A, "#/pool/public/het");
    run(A, 'poolSetGpuFilter("het", "rocm|AMD Instinct MI300X|192")');
    run(A, 'ME = {...ME, admin: false, pools: ["pool:het"], pool_member: true}; delete D.pool.pools[0].members; delete D.pool.pools[0].shares;');
    const pUsr = page(A, "#/pool/public/het");
    ok(run(A, 'Object.keys(POOL_GPU_FILTERS).every(k => k.startsWith("user:"))'), "角色变化后应隔离并清理旧视角筛选");
    ok(!pUsr.includes("Alice"), "纯池成员视图不得泄露管理员名册 Alice");
    has(pUsr, "pool-gpu-seg", "纯池成员应可使用展示层卡型筛选");
  });

  ta("overview", "#455 算力池多用户调度权重可视化 GUI（抽屉实时调权、池卡片只读/管理份额条与调度卡加权）", async () => {
    const OPTS = {
      pools: [{id: "shared", host_id: "pool", label: "共有算力池", hosts: ["srv-a"], members: ["amy", "bob"],
               member_weights: {amy: 2}, exclusive: false, worker_home: "/root/data1/labmon", lists: 1}],
      hosts: [
        {id: "srv-a", label: "srv-a（A6000）", worker_home: "/root/data1/labmon", gpus: 4, returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "shared", pool_label: "共有算力池"},
        {id: "srv-c", label: "srv-c（A6000）", worker_home: "/root/data1/labmon", gpus: 4, returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null},
      ],
      fleet_servers: [],
      users: [{name: "amy", fleet_person: "OWNER"}, {name: "bob", fleet_person: "PERSON3"}],
      admins: [{name: "boss", fleet_person: "BOSS"}],
      error: null,
    };

    // 1. 管理员算力池页：展示紧凑成员份额分布条（加权分配、折算卡数）与「调权重」按钮
    const A = accCtx(OV, ADMIN_ME);
    run(A, `POSTED = []; collectNow = () => {};`);
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, json: async () => OPTS});
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({msg: "已保存"})});
    };
    const admPool = page(A, "#/pool");
    clean(admPool, "#455/#1120 管理员算力池页");
    has(admPool, "pool-slim-bar"); has(admPool, "成员已占"); has(admPool, "成员实时用量");
    has(admPool, "2×A6000 48G", "#1151 池卡头展示卡型显存汇总");
    has(admPool, "近 24h 算力 <b class=\"num\">62%</b>", "#1151/#1153 顶栏状态带展示近 24h 算力");
    has(admPool, "OWNER"); has(admPool, "×2"); has(admPool, "PERSON3");
    ok(!admPool.includes('data-drw="#/pool/edit/shared">调权重</button>'), "份额条右侧不再重复渲染与标题栏编辑打开同一抽屉的调权重按钮");
    ok(/data-drw="#\/pool\/edit\/shared"[^>]*>(?:<svg[\s\S]*?<\/svg>)?编辑<\/button>/.test(admPool), "池卡标题栏保留唯一编辑按钮");
    // #581、#671、#1151 池卡上的共享队列与双表竞争顺位一致：认领中几行、借来的卡、积压几行，且成员实时用量与调度表人行同步标出 #1/#2
    const SM = accCtx(J("overview_shared.json"), ADMIN_ME);
    const smPool = page(SM, "#/pool"); clean(smPool, "#581 共享队列池卡");
    has(smPool, "共享清单 1 条；认领中 srv-a 2 行；借来的卡 1 台认领 1 行；积压 3 行");
    const smPps = smPool.match(/<tr class="sch-pp[^"]*"[\s\S]*?<\/tr>/g) || [];
    ok(smPps.length === 2, "共有算力池管理员视图调度表应列出 2 位成员人行，实得 " + smPps.length);
    has(smPps[0], 'fair-rk sch-rk"'); has(smPps[0], ">#1</span>"); has(smPps[0], "OWNER");
    has(smPps[1], 'fair-rk sch-rk"'); has(smPps[1], ">#2</span>"); has(smPps[1], "PERSON3");
    ok(!smPool.includes("待迁") && !page(SM, "#/").includes("待迁"), "部署那次的迁移删了：池卡与总览不再写待迁");
    ok(!admPool.includes("调度方式"), "池卡没有调度方式");

    // 2. 本池普通成员（OVUP）算力池页（#1187）：顶部 3 色实时卡位条 + 1 行资源水位摘要 + 3 格可用算力卡 + 同池成员实名实时用量（含权重与顺位、无重复空闲计数）+ 折叠机架，无全员彩虹条、无编辑按钮、无账号键或他人项目泄露
    const UM = accCtx(OVUP, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    const uPool = page(UM, "#/pool");
    clean(uPool, "#455/#1120/#1130/#1187 普通池成员算力池页");
    has(uPool, "pool-slim-bar"); has(uPool, "我的可用算力"); has(uPool, "各主机与每张卡明细");
    has(uPool, "实时资源水位"); has(uPool, "×2");
    has(uPool, "成员实时用量"); has(uPool, "实色为保底内 · 斜纹为超保底突发 · 竖线为保底参考");
    has(uPool, 'class="pm-row is-self"'); has(uPool, 'pm-me">你</span>');
    has(uPool, "PERSON3"); has(uPool, "PERSON5"); has(uPool, "其余 1 人未占用");
    ok(!uPool.includes("其余 1 位成员当前未占用"), "实名成员行已包含未占用成员，不得再重复叠加 idle_other_count");
    ok(!uPool.includes("其他成员 1") && !uPool.includes("他人已匿名"), "新快照普通池成员不再使用旧匿名编号");
    ok(!uPool.includes("成员调度份额") && !uPool.includes("pool-wbar"), "普通池成员不渲染全员彩虹权重条");
    ok(!uPool.includes("调权重") && !uPool.includes('data-drw="#/pool/edit/'), "普通池成员不应出现编辑或调权重按钮");
    ok(!uPool.includes("amy、bob") && !uPool.includes("proj-b"), "普通池成员不得看到成员账号清单或他人项目名");

    // 3. 管理员打开编辑抽屉：单一合并的「池成员与调度权重」列表（步进、点击直输、管理员纳入、恢复均分与保存载荷；无重复滑块与快捷档按钮）
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    const drw0 = el(A, "drwp").innerHTML;
    clean(drw0, "#455/#1110 编辑抽屉合并成员与权重区");
    has(drw0, "池成员与调度权重"); has(drw0, 'id="plwbar"'); has(drw0, "约 2.7 卡"); has(drw0, "约 1.3 卡");
    ok(!drw0.includes('type="range"') && !drw0.includes("pw-qk") && !drw0.includes('data-pl="pwset"'), "抽屉已删除重复滑块与快捷档按钮，保留唯一紧凑步进胶囊");
    has(drw0, 'data-pl="pwreset"'); has(drw0, 'data-pl="pwaddadm" data-v="boss"');
    // 勾上 srv-c 变 8 卡，折算卡数即时联动（67% * 8 ≈ 5.3 卡）
    run(A, `poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change")`);
    has(el(A, "drwp").innerHTML, "约 5.3 卡");
    // 步进调高 bob 到 ×2（1 → 1.5 → 2，变 2:2 即 50% / 约 4.0 卡）
    run(A, `poolAct("pwu", {v: "bob"}); poolAct("pwu", {v: "bob"})`);
    has(el(A, "drwp").innerHTML, "约 4.0 卡");
    // 步进调高 amy（2 → 3），直输调低 bob 到 0.5，点击直输 amy 为 4.5
    run(A, `poolAct("pwu", {v: "amy"})`);
    ok(run(A, `PM.form.weights.amy === 3`), "步进调高应从 2 到 3");
    run(A, `poolAct("pwe", {v: "bob"}); poolWCommit("bob", "0.5")`);
    ok(run(A, `PM.form.weights.bob === 0.5`), "直输 0.5 应生效");
    run(A, `poolAct("pwe", {v: "amy"})`);
    has(el(A, "drwp").innerHTML, 'data-plwin="amy"');
    run(A, `poolWCommit("amy", "4.5")`);
    ok(run(A, `PM.form.weights.amy === 4.5`), "直输提交 4.5 应生效");
    // 纳入管理员 boss 并步进两次设权重 ×2（1 → 1.5 → 2）
    run(A, `poolAct("pwaddadm", {v: "boss"})`);
    run(A, `poolAct("pwu", {v: "boss"}); poolAct("pwu", {v: "boss"})`);
    has(el(A, "drwp").innerHTML, "BOSS");
    // 提交保存：载荷含准确 member_weights
    await run(A, `poolAct("save", {})`);
    const req1 = run(A, "POSTED[0]");
    ok(req1 && req1[0] === "api/pools/save"
       && req1[1].member_weights?.amy === 4.5 && req1[1].member_weights?.bob === 0.5 && req1[1].member_weights?.boss === 2,
       "保存载荷 member_weights 不对：" + JSON.stringify(req1));
    // 重新打开抽屉，测试一键恢复均分（传 {}）
    run(A, "POSTED = []");
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    run(A, `poolAct("pwreset", {})`);
    ok(/data-pl="pwreset"[^>]*disabled/.test(el(A, "drwp").innerHTML), "恢复均分后恢复均分按钮应禁用");
    await run(A, `poolAct("save", {})`);
    const req2 = run(A, "POSTED[0]");
    ok(req2 && JSON.stringify(req2[1].member_weights) === "{}", "恢复均分保存应提交空对象 {}：" + JSON.stringify(req2));
    // P2 回归：1) members 含已升管理员账号时按小写唯一去重，不重复渲染「账号不存在」与两份权重控件；2) 高级设置 advDirty 与共享 poolUrpError 校验自动展开
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    const p2Html = run(A, `(() => {
      PM.form.members.add("boss");
      PM.form.weightAdmins.add("boss");
      return poolDrawer("shared");
    })()`);
    ok(!p2Html.includes("账号不存在"), "已升管理员的成员不应作为账号不存在重复出现在普通成员列表");
    ok((p2Html.match(/data-pl="pwe" data-v="boss"/g) || []).length === 1, "已升管理员的成员只能渲染 1 份权重控件");
    ok(!p2Html.includes('data-plfold="adv" open'), "高级设置未改且无错时应默认折叠");
    run(A, `poolAct("autorenew", {v: "0"})`);
    has(el(A, "drwp").innerHTML, 'data-plfold="adv" open', "修改池优雅自动续租后高级设置应因 advDirty 自动展开");
    run(A, `poolAct("autorenew", {v: "auto"}); poolInput({dataset: {plf: "user_root_prefix"}, value: "rel/path"}, "change")`);
    has(el(A, "drwp").innerHTML, 'data-plfold="adv" open', "目录围栏校验报错时高级设置应保持展开");
    has(el(A, "drwp").innerHTML, "成员项目目录围栏须为绝对路径", "共享 poolUrpError 校验文案应显示在底栏");

    // 4. 调度卡加权应得份额：管理员多用户按 pw / totW 计算；普通用户按后端纯匿名 people_w 分母计算
    const SW = JSON.parse(JSON.stringify(OV));
    SW.sched.projects = [
      {...OV.sched.projects[0], id: "proj-a", person: "AMY", pk: "k1", puse: 10, pw: 2, w: 1, use: 10, cards: 1, queued: 0, waiting: 0},
      {...OV.sched.projects[1], id: "proj-b", person: "BOB", pk: "k2", puse: 5, pw: 1, w: 1, use: 5, cards: 1, queued: 0, waiting: 0},
    ];
    SW.sched.use_sum = 15;
    const AW = accCtx(SW, ADMIN_ME);
    const scAdmin = run(AW, "schedCard()");
    clean(scAdmin, "#455 管理员加权调度卡");
    has(scAdmin, "/ 67%", "权重 2/(2+1) 应得 67%");
    has(scAdmin, "/ 33%", "权重 1/(2+1) 应得 33%");
    has(scAdmin, "×2");
    const SWU = JSON.parse(JSON.stringify(OVU));
    SWU.sched.projects = [{...SW.sched.projects[0]}];
    SWU.sched.people_n = 2;
    SWU.sched.people_w = 3;
    SWU.sched.cpeople_n = 2;
    SWU.sched.cpeople_w = 3;
    SWU.sched.use_sum = 15;
    SWU.sched.cuse_sum = 15;
    const UW = accCtx(SWU, OWNER_ME);
    const scUserCard = run(UW, "schedCard()");
    const scUserBar = run(UW, "personBar([D.sched.projects[0]])");
    has(scUserCard, "我的竞争期份额", "普通用户算力池页应顶部露出我的竞争期份额");
    has(scUserBar, "/ 67%", "普通用户按 cpeople_w=3 与本人 pw=2 应得 67%");
    has(tips(scUserBar), "总权重 3");
  });

  ta("overview", "#890 部分 A：「+ 开新的」GPU 卡数控件、动态上限约束、余量不足提示与提交透传", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    run(C, `PLANS = []; STARTS = [];
      fetch = async u => {
        if (String(u).startsWith("fleet/plan.json")) {
          PLANS.push(String(u));
          const qs = new URLSearchParams(String(u).split("?")[1] || "");
          const gp = Number(qs.get("gpus") || 1);
          const sp = qs.get("spec") || "s1";
          const avail = sp === "s2" ? 1 : 2;
          const okSpec = gp <= avail;
          return {ok: true, status: 200, json: async () => ({
            kind: "open", pool: "pool-private", person: qs.get("person") || "ME",
            job: "ME-2", name: "ME-2", spec: sp, orig_spec: "s1",
            spec_name: sp === "s2" ? "node2-2GPU" : "priv-1GPU",
            gpus: gp, orig_gpus: 1, port: "15161", image: "registry.local/lab/ubuntu:me",
            image_src: "这人的设置", run_cmd: "sleep infinity", nodes: ["root@192.0.2.1"],
            specs: [
              {specificationId: "s1", specificationName: "priv-1GPU", quantityAvailable: 2, specificationAmount: 4, isSchedule: 0, queueNum: 0},
              {specificationId: "s2", specificationName: "node2-2GPU", quantityAvailable: 1, specificationAmount: 2, isSchedule: 0, queueNum: 0},
            ],
            items: [
              {code: "job", item: "作业名", ok: true, note: "ME-2"},
              {code: "port", item: "端口", ok: true, note: "15161"},
              {code: "image", item: "镜像", ok: true, note: "registry.local/lab/ubuntu:me"},
              {code: "quota", item: "配额", ok: true, note: "专用池开完 3 / 4 台"},
              {code: "spec", item: "规格", ok: okSpec, note: okSpec ? ("需要 " + gp + " 卡，上次核对时空 " + avail + " / 4") : ("需要 " + gp + " 卡，但上次核对时空 " + avail + " / 4")},
            ],
          })};
        }
        return {ok: true, status: 200, json: async () => ({})};
      };
      startOp = async (kind, body) => { STARTS.push([kind, body]); };`);

    // 1. 打开「+ 开新的」向导：默认 1 卡，展示 1–4 卡按钮，3/4 卡超出空余 2 卡时标 .zero
    await run(C, 'fopAct("wiz", {kind: "open", pool: "pool-private", name: "ME"})');
    await new Promise(r => setTimeout(r, 0));
    const w1 = run(C, "wizForm()");
    clean(w1, "#890 开新向导默认 1 卡");
    has(w1, "GPU 卡数");
    has(w1, 'data-wg="1"'); has(w1, 'data-wg="2"'); has(w1, 'data-wg="3"'); has(w1, 'data-wg="4"');
    ok(/class="pchip gpchip on"[^>]*data-wg="1"/.test(w1), "默认应选中 1 卡");
    ok(/class="pchip gpchip zero"[^>]*data-wg="3"/.test(w1), "3 卡大于余量 2 应标 .zero");
    has(w1, "当前规格空 2 / 4 卡");
    has(w1, "给 ME 开机");
    ok(run(C, 'PLANS[0].includes("gpus=1")'), "预览请求应携带 gpus=1：" + run(C, "PLANS[0]"));

    // 2. 点击 2 卡：按钮文案更新为「给 ME 开 2 卡机」，高级参数展示 GPU 卡数，提交透传 gpus: 2
    clickOn(C, "[data-wg]", {wg: "2"}, "button");
    await new Promise(r => setTimeout(r, 0));
    run(C, "FWIZ.adv = true");
    const w2 = run(C, "wizForm()");
    has(w2, "GPU <b>2 卡</b>");
    has(w2, "<span>GPU 卡数</span><span>2 卡</span>");
    has(w2, "给 ME 开 2 卡机");
    ok(!/data-fop="wizgo" disabled/.test(w2), "余量足够时 2 卡应允许提交");
    await run(C, 'fopAct("wizgo")');
    ok(run(C, 'STARTS.length === 1 && STARTS[0][0] === "open" && STARTS[0][1].gpus === 2'), "wizgo 提交未透传 gpus=2：" + JSON.stringify(run(C, "STARTS")));

    // 3. 点击 4 卡（超余量 2）：核对行标错且禁用提交
    clickOn(C, "[data-wg]", {wg: "4"}, "button");
    await new Promise(r => setTimeout(r, 0));
    const w4 = run(C, "wizForm()");
    has(w4, "需要 4 卡，但上次核对时空 2 / 4");
    ok(/data-fop="wizgo" disabled/.test(w4), "余量不足时 4 卡必须禁用提交");

    // 4. 切换到上限为 2 卡的新规格 s2：自动把 gpus 从 4 夹紧到 2
    clickOn(C, "[data-ws]", {ws: "s2"}, "button");
    await new Promise(r => setTimeout(r, 0));
    ok(run(C, "FWIZ.gpus === 2"), "切换低上限规格应自动夹紧 gpus 到 2：" + run(C, "FWIZ.gpus"));

    // 5. 非法卡数（0 / 超过规格上限）：立即拦截并禁用提交
    run(C, 'FWIZ.gpus = "0"');
    const wZero = run(C, "wizForm()");
    has(wZero, "GPU 卡数须为至少 1 张的整数");
    ok(/data-fop="wizgo" disabled/.test(wZero), "0 卡必须禁用提交");
    run(C, 'FWIZ.gpus = "5"');
    const wOver = run(C, "wizForm()");
    has(wOver, "GPU 卡数不能超过当前规格上限 2 卡");
    ok(/data-fop="wizgo" disabled/.test(wOver), "超规格上限必须禁用提交");
  });

  ta("overview", "#890/#1100：「与平台核对」未登记作业一键登记为组内服务器与纳管为自用主机、权限隔离、XSS 转义与窄屏滚动保护", async () => {
    // 1. 内网管理员：展示未登记作业表（包 .scroll），所有未登记作业均展示连接信息与双操作按钮（主：登记为组内服务器，次：纳管为自用主机）
    const A = accCtx(OV, {...ADMIN_ME, fleet_person: "ME", entry: "lan"}, "#/hosts/scm");
    run(A, "UNLISTED_CALLS = []; collectNow = () => {};");
    const fl = page(A, "#/hosts/scm");
    clean(fl, "#1100 内网管理员未登记作业表");
    has(fl, 'id="fleet-unlisted"');
    has(fl, '<div class="scroll"><table class="utbl">');
    has(fl, "ME-4gpu");
    has(fl, "4 卡");
    has(fl, "PERSON3-2");
    has(fl, 'data-fop="register-pick" data-id="j_member_unlisted"');
    has(fl, 'data-fop="adopt-pick" data-id="j_member_unlisted"');
    has(fl, 'data-fop="register-pick" data-id="j_own_4gpu"');
    has(fl, 'data-fop="adopt-pick" data-id="j_own_4gpu"');
    ok(!fl.includes("他人作业（不可纳管）"), "已移除冗余「他人作业（不可纳管）」提示");
    ok(!fl.includes("非本人账号作业"), "已移除冗余「非本人账号作业」提示");
    ok(fl.indexOf('data-fop="register-pick" data-id="j_member_unlisted"') < fl.indexOf('data-fop="adopt-pick" data-id="j_member_unlisted"'),
      "主动作「登记为组内服务器」应在次动作「纳管为自用主机」之前");

    // 2. 点击「登记为组内服务器」打开浮窗（预填 suggested_holder/suggested_id、datalist 组员列表、无 <form>），提交走 POST api/fleet/register
    await run(A, 'fopAct("register-pick", {ids: ["j_member_unlisted"]})');
    const regPopHtml = page(A, "#/hosts/scm");
    clean(regPopHtml, "#1100 登记为组内服务器浮窗");
    has(regPopHtml, "登记作业 PERSON3-2 为组内服务器？");
    has(regPopHtml, "不安装、不拉起 worker");
    has(regPopHtml, 'id="freg-holder"');
    has(regPopHtml, 'value="PERSON3"');
    has(regPopHtml, 'id="freg-id"');
    has(regPopHtml, 'value="2-15162"');
    has(regPopHtml, '<div class="freg-fld">');
    has(regPopHtml, '<datalist id="freg-people-j_member_unlisted">');
    ok(!/<div class="adopt-pop">[\s\S]*?<form\b/.test(regPopHtml), "登记浮窗不得新增 <form> 标签");
    run(A, `POP.draft.holder = "PERSON3"; POP.draft.id = "2-15162";
      fetch = async (u, o) => {
        UNLISTED_CALLS.push([u, o?.method, o?.body ? JSON.parse(o.body) : null]);
        if (UNLISTED_CALLS.length === 1) return {ok: false, status: 409, json: async () => ({error: "端口冲突"})};
        const ops2 = JSON.parse(JSON.stringify(fops()));
        ops2.platform.running = ops2.platform.running.map(r => r.id === "j_member_unlisted" ? {...r, sid: "2-15162"} : r);
        return {ok: true, status: 200, json: async () => ({id: "2-15162", msg: "已登记为组内服务器 2-15162", ops: ops2})};
      };`);
    await run(A, 'fopAct("register-go", {ids: ["j_member_unlisted"]})');
    has(page(A, "#/hosts/scm"), "端口冲突");
    await run(A, 'fopAct("register-go", {ids: ["j_member_unlisted"]})');
    const regDone = page(A, "#/hosts/scm");
    clean(regDone, "#1100 登记组内服务器成功后视图");
    has(regDone, "已登记为组内服务器 2-15162");
    has(regDone, 'data-drw="#/hosts/scm/srv/2-15162"');
    ok(!regDone.includes('data-id="j_member_unlisted"'), "已登记作业应从未登记列表移除");
    const regCall = run(A, "UNLISTED_CALLS[1]");
    ok(regCall && regCall[0] === "api/fleet/register" && regCall[1] === "POST"
       && regCall[2]?.job_id === "j_member_unlisted" && regCall[2]?.holder === "PERSON3" && regCall[2]?.id === "2-15162",
       "登记 POST 载荷不符：" + JSON.stringify(regCall));

    // 3. 点击「纳管为自用主机」打开浮窗（含非组员独用二次确认提示、预填 suggested_id/标签，无 <form>），提交走 POST api/fleet/adopt
    await run(A, 'fopAct("adopt-pick", {ids: ["j_own_4gpu"]})');
    const popHtml = page(A, "#/hosts/scm");
    clean(popHtml, "#1100 纳管为自用主机确认浮窗");
    has(popHtml, "纳管作业 ME-4gpu 为自用主机？");
    has(popHtml, "请确认这台机不是给其他组员独用的");
    has(popHtml, 'id="fadopt-id"');
    has(popHtml, 'value="1-15160"');
    has(popHtml, 'value="1-15160（自用）"');
    ok(!/<div class="adopt-pop">[\s\S]*?<form\b/.test(popHtml), "纳管浮窗不得新增 <form> 标签");
    run(A, `POP.draft.id = "my-4gpu"; POP.draft.label = "四卡主力";
      fetch = async (u, o) => {
        UNLISTED_CALLS.push([u, o?.method, o?.body ? JSON.parse(o.body) : null]);
        const ops2 = JSON.parse(JSON.stringify(fops()));
        ops2.platform.running = ops2.platform.running.map(r => r.id === "j_own_4gpu" ? {...r, sid: "自用 my-4gpu"} : r);
        return {ok: true, status: 200, json: async () => ({id: "my-4gpu", msg: "已纳管为自用主机 my-4gpu", ops: ops2})};
      };`);
    await run(A, 'fopAct("adopt-go", {ids: ["j_own_4gpu"]})');
    const doneHtml = page(A, "#/hosts/scm");
    clean(doneHtml, "#1100 纳管成功后视图");
    has(doneHtml, "已纳管为自用主机 my-4gpu");
    has(doneHtml, 'data-drw="#/host-drw/my-4gpu"');
    ok(!doneHtml.includes('data-id="j_own_4gpu"'), "已纳管作业应从未登记列表移除");
    const adoptCall = run(A, "UNLISTED_CALLS[2]");
    ok(adoptCall && adoptCall[0] === "api/fleet/adopt" && adoptCall[1] === "POST"
       && adoptCall[2]?.job_id === "j_own_4gpu" && adoptCall[2]?.id === "my-4gpu" && adoptCall[2]?.label === "四卡主力",
       "纳管 POST 载荷不符：" + JSON.stringify(adoptCall));

    // 4. 公网入口管理员：只读提示「仅限内网入口登记/纳管」，严禁露出登记/纳管按钮
    const P = accCtx(OV, {...ADMIN_ME, fleet_person: "ME", entry: "public", public_ops: true}, "#/hosts/scm");
    const pubHtml = page(P, "#/hosts/scm");
    has(pubHtml, "仅限内网入口登记/纳管");
    ok(!pubHtml.includes('data-fop="register-pick"'), "公网入口绝不能渲染登记按钮");
    ok(!pubHtml.includes('data-fop="adopt-pick"'), "公网入口绝不能渲染纳管按钮");

    // 5. 普通用户：绝不渲染平台未登记作业卡片
    const U = accCtx(OVU, OWNER_ME, "#/hosts/scm");
    ok(!page(U, "#/hosts/scm").includes("fleet-unlisted"), "普通用户绝不能看到平台未登记作业列表");

    // 6. 恶意快照（OVE）XSS 转义（含列表、登记浮窗与纳管浮窗）
    const E = ovCtx(OVE, RR, "#/hosts/scm");
    clean(page(E, "#/hosts/scm"), "#1100 恶意未登记作业列表");
    const badJid = run(E, 'fops().platform.running[1].id');
    await run(E, `fopAct("register-pick", {ids: [${JSON.stringify(badJid)}]})`);
    clean(page(E, "#/hosts/scm"), "#1100 恶意登记组内服务器浮窗");
    await run(E, `fopAct("adopt-pick", {ids: [${JSON.stringify(badJid)}]})`);
    clean(page(E, "#/hosts/scm"), "#1100 恶意纳管确认浮窗");
  });

  t("overview", "#889 PR3 算力池异构混池/8卡机架/多卡编组/留卡槽位/nofit细分、池抽屉卡型、组内逐卡保活/借用受阻卡与隐私脱敏/XSS", () => {
    const {OVMG, OVMGU, accCtx, ADMIN_ME, OWNER_ME, drw, clone} = ctx;
    const A = accCtx(OVMG, ADMIN_ME, "#/pool");
    const hPool = page(A, "#/pool");
    const hMaint = page(A, "#/pool/public/maint");
    const hBothPools = OVMG.pool.pools.map(p => page(A, `#/pool/public/${encodeURIComponent(p.id)}`)).join("");
    clean(hPool, "#889 管理员多卡算力池页");
    clean(hMaint, "#889 管理员维护池页");
    // 1. 混池头：最大单机空卡、按卡数规格分布（含维护/离线计数）
    has(hPool, "单机最大空 1 卡", "混池页头应显示单机最大空卡");
    has(hPool, "1×4卡", "混池页头应显示 4 卡规格分布");
    has(hPool, "2×1卡", "混池页头应显示 1 卡规格分布");
    has(hMaint, "1 维护", "维护池规格分布应标出维护台数");
    has(hMaint, "1 离线", "维护池规格分布应标出离线台数");
    // 2. 机架卡：异构卡型、多卡徽标 .ps-mg + data-jgrp、留卡槽位 .pslot.hold、8 卡 .prc-wide + .pslots.c8
    has(hBothPools, "2×A100 + 2×L40", "4 卡异构机架卡头应展示 2×A100 + 2×L40");
    has(hBothPools, 'class="ps-mg num">2卡</span>', "2 卡任务卡槽应渲染 2卡 统一徽标");
    has(hBothPools, 'class="ps-mg num">4卡</span>', "4 卡任务卡槽应渲染 4卡 统一徽标");
    has(hBothPools, 'data-jgrp="gpu4-a:', "多卡任务卡槽应带 data-jgrp 联动标识");
    has(hBothPools, 'data-jgrp="gpu8-d:', "8 卡机 4 卡任务卡槽应带 data-jgrp 联动标识");
    has(hBothPools, 'class="pslot hold"', "排空留卡槽位应渲染 .pslot.hold");
    has(hBothPools, "排空留卡", "排空留卡槽位应展示排空留卡文字");
    has(hBothPools, 'class="prc prc-wide"', "8 卡主机应使用宽机架卡 .prc-wide 防 .pslots.c8 压字");
    has(hBothPools, 'class="pslots c8"', "8 卡主机卡槽应使用 .pslots.c8");
    // 3. 等待区 nofit_reason 精确区分
    has(hBothPools, "无匹配规格", "全池无匹配卡数主机应标「无匹配规格」");
    has(hBothPools, "匹配机维护", "匹配规格主机均 drain 时应标「匹配机维护」");
    has(hBothPools, "匹配机离线", "匹配规格主机均离线时应标「匹配机离线」");
    page(A, "#/pool");
    // 4. 池管理抽屉候选主机勾选行展示卡数与卡型
    drw(A, "#/pool/edit/mix");
    run(A, `PM.loading = false; PM.opts = {hosts: [
      {id: "gpu4-a", label: "gpu4-a（4卡异构）", gpus: 4, gpu_names: ["NVIDIA A100-SXM4-40GB", "NVIDIA A100-SXM4-40GB", "NVIDIA L40", "NVIDIA L40"], worker_home: "/root/data1/labmon", pool_id: "mix", eligible: true, standalone: false, borrow: false, returned: false},
      {id: "gpu8-d", label: "gpu8-d（8卡）", gpus: 8, gpu_names: Array(8).fill("NVIDIA A100-SXM4-80GB"), worker_home: "/root/data1/labmon", pool_id: null, eligible: true, standalone: false, borrow: false, returned: false},
    ], users: [{name: "amy", fleet_person: "OWNER"}, {name: "bob", fleet_person: "PERSON3"}], fleet_servers: [], pools: D.pool.pools};`);
    const pDrw = drw(A, "#/pool/edit/mix");
    clean(pDrw, "#889 算力池编辑抽屉");
    has(pDrw, '<span class="badge b-mute num">2×A100 + 2×L40</span>', "池抽屉候选主机应展示异构卡数与卡型");
    has(pDrw, '<span class="badge b-mute num">A100 ×8</span>', "池抽屉候选主机应展示同构卡数与卡型");
    // 5. 组内页多卡混合保活 + 借用机 keepText 每卡/合计 + stuck_gpus
    const hScm = page(A, "#/hosts/scm");
    clean(hScm, "#889 组内多卡页");
    has(hScm, "1忙·2保活·1空", "组内 4 卡机应展示逐卡混合保活态而非折叠误报");
    has(hScm, "给对方留每卡显存 8 GiB（0 号卡与对方在用卡预留，至多 2 卡共 16 GiB）", "组内多卡借用机卡片徽标悬停应透传 ngpus 展示多卡预留口径");
    const dScm = drw(A, "#/hosts/scm/srv/fleet-4mix");
    clean(dScm, "#889 组内 4 卡机抽屉");
    has(dScm, "1忙·2保活·1空", "组内 4 卡机抽屉应展示逐卡混合保活态");
    const dBrw = drw(A, "#/hosts/scm/srv/brw2-a");
    clean(dBrw, "#889 借用 2 卡机抽屉");
    has(dBrw, "每卡显存 8 GiB（0 号卡与对方在用卡预留，至多 2 卡共 16 GiB）", "借用多卡机抽屉应标清每卡预留与至多全卡合计");
    has(dBrw, "受阻卡", "借用机有 guest.stuck_gpus 时应展示受阻卡行");
    has(dBrw, "GPU 0", "受阻卡行应标出受阻卡号 GPU 0");
    // 复审回归（PR #911 comment 4852507465）：borrowSay 中 x.reserve.peak.vram 是整机合计峰值，多卡必须标「全卡合计显存」而非「每卡显存」
    const bSay4 = run(A, `borrowSay({
      id: "srv-4g-peak", holder: "OWNER", using: "轻用",
      sample: {gpus: [0, 1, 2, 3].map(i => ({i, name: "A100"}))},
      reserve: {vram: 6, ram: 16, cpu: 4, peak: {vram: 24, ram: 12, cpu: 3}},
    }, {away: false, until: ""})`);
    has(bSay4, "给对方留每卡显存 6 GiB（0 号卡与对方在用卡预留，至多 4 卡共 24 GiB）", "多卡 borrowSay 预留项应按 keep_left 口径标清每卡与至多合计");
    has(bSay4, "最多用到全卡合计显存 24 GiB", "多卡 borrowSay 历史峰值 x.reserve.peak.vram 必须标为全卡合计显存");
    ok(!bSay4.includes("最多用到每卡显存") && !bSay4.includes("96 GiB"), "绝不可将整机合计历史峰值误标为每卡显存或乘以卡数：" + bSay4);
    const bSay1 = run(A, `borrowSay({
      id: "srv-1g-peak", holder: "OWNER", using: "轻用",
      sample: {gpus: [{i: 0, name: "A100"}]},
      reserve: {vram: 6, ram: 16, cpu: 4, peak: {vram: 8, ram: 12, cpu: 3}},
    }, {away: false, until: ""})`);
    has(bSay1, "最多用到显存 8 GiB", "单卡 borrowSay 历史峰值保持原样");
    ok(!bSay1.includes("全卡合计显存"), "单卡 borrowSay 不应赘述全卡合计");
    // 6. 普通用户隐私脱敏隔离与同池成员实名透明（#1187）
    const U = accCtx(OVMGU, {...OWNER_ME, hosts: ["gpu4-a", "gpu1-b", "gpu1-c", "gpu8-d"], pools: ["pool:mix", "pool:maint"], pool_member: true}, "#/pool");
    const hPoolU = page(U, "#/pool");
    clean(hPoolU, "#889/#1187 普通用户多卡算力池页");
    has(hPoolU, 'class="pslot hold"', "普通用户算力池页应看到留卡排空槽位");
    has(hPoolU, "为 4 卡独占任务排空留卡", "普通用户算力池页应显示脱敏留卡原因");
    has(hPoolU, "成员实时用量", "普通用户多卡算力池页应展示成员实时用量");
    has(hPoolU, "PERSON3"); has(hPoolU, "PERSON5"); has(hPoolU, "PERSON6");
    has(hPoolU, "其余 2 人未占用");
    ok(!hPoolU.includes("其余 2 位成员当前未占用"), "同池实名行已包含未占用成员，不得重复叠加 idle_other_count");
    ok(!hPoolU.includes("bob_mp4_excl") && !hPoolU.includes("sec_repo") && !hPoolU.includes("proj-b"),
      "普通用户算力池页严禁泄露他人留卡/排队任务名、项目名或路径");
    // 7. XSS 转义检查
    const SE = clone(OVMG);
    SE.hosts[0].status.info.gpus[0].name = "A100 " + BAD;
    SE.hosts[0].status.room.hold_summary[0].label = "排空" + BAD;
    SE.hosts.find(x => x.id === "brw2-a").status.guest.stuck_gpus = ["GPU-" + BAD];
    const E = accCtx(SE, ADMIN_ME, "#/pool");
    clean(page(E, "#/pool"), "#889 算力池页恶意字段转义");
    clean(drw(E, "#/host-drw/gpu4-a"), "#889 主机抽屉恶意字段转义");
    clean(drw(E, "#/hosts/scm/srv/brw2-a"), "#889 借用抽屉恶意字段转义");
  });

  t("overview", "#903 多卡配额核算与平台余量联动：4 卡占满专用池、specs 为空或 0 余量同步禁用「+ 开新的」与分配一台", () => {
    const {clone} = ctx;
    // 1. 1 台 4 卡容器占满 4 卡专用池（private=4, private_servers=1, private_max=4, specs=[]）
    const S4 = clone(OV);
    S4.fleet.quota = {private: 4, private_servers: 1, private_max: 4, public: 1, public_servers: 1, public_max: 2, private_pools: ["pool-private"]};
    S4.fleet.ops.pools["pool-private"].specs = [];
    S4.fleet.ops.pools["pool-private"].avail_gpus = 0;
    S4.fleet.ops.pools["pool-private"].exhausted = true;
    const C4 = ovCtx(S4, RR, "#/hosts/scm");
    const h4 = page(C4, "#/hosts/scm");
    clean(h4, "#903 4卡占满专用池");
    has(h4, "4 / 4 卡（1 台）", "顶部指标应展示 4 / 4 卡（1 台）");
    has(h4, "专用池已占 4 / 4 卡（1 台）", "专用池标题栏应展示 4 / 4 卡（1 台）");
    has(h4, ">已满</span>", "专用池占满应标已满");
    ok(!h4.includes("还能开 3 台"), "绝不再误报还能开 3 台");
    ok(!/data-kind="open" data-pool="pool-private"/.test(h4), "配额已满不该渲染可点击的 + 开新的");
    ok(!/data-kind="open" data-pool="pool-private"/.test(run(C4, 'givePicker("NEWBIE")')), "分配一台不应列出已满专用池开新");

    // 2. 配额未满（1 / 4 卡）但平台 specs 为空（pools_t 非空）：置灰禁用 + 开新的并提示原因，givePicker 同步隐藏
    const SEmpty = clone(OV);
    SEmpty.fleet.quota = {private: 1, private_servers: 1, private_max: 4, public: 1, public_servers: 1, public_max: 2, private_pools: ["pool-private"]};
    SEmpty.fleet.ops.pools["pool-private"].specs = [];
    SEmpty.fleet.ops.pools["pool-private"].avail_gpus = 0;
    SEmpty.fleet.ops.pools["pool-private"].exhausted = true;
    const CE = ovCtx(SEmpty, RR, "#/hosts/scm");
    const hE = page(CE, "#/hosts/scm");
    clean(hE, "#903 平台 specs 为空");
    has(hE, "暂无可用（可能已满）", "标题应保留平台暂无可用提示");
    has(hE, "节点/池余量已满，需先关机或换人", "平台余量已满时应明确提示原因");
    has(hE, 'class="fc add add-grab"', "平台余量已满时池尾应切换为可点击的「满卡 · 挂自动抢卡」卡片");
    has(hE, "满卡 · 挂自动抢卡");
    ok(!/data-kind="open" data-pool="pool-private"/.test(hE), "平台余量已满绝不可挂载可点击 data-kind=open");
    ok(!hE.includes("还能开 3"), "平台余量已满绝不可误报还能开 3 台/卡");
    ok(!/data-kind="open" data-pool="pool-private"/.test(run(CE, 'givePicker("NEWBIE")')), "givePicker 同步隐藏余量已满池的开新入口");

    // 3. 配额未满但平台所有规格 quantityAvailable <= 0（由后端透出 avail_gpus=0, exhausted=true）：同样置灰禁用 + 开新的且 givePicker/newDrawer 同步拦截
    const SZero = clone(SEmpty);
    SZero.fleet.ops.pools["pool-private"].specs = [
      {specificationId: "s1", specificationName: "nodeA-1GPU", quantityAvailable: 0, specificationAmount: 4, isSchedule: 0, queueNum: 0},
      {specificationId: "s2", specificationName: "nodeB-1GPU", quantityAvailable: 0, specificationAmount: 4, isSchedule: 0, queueNum: 0},
    ];
    SZero.fleet.ops.pools["pool-private"].avail_gpus = 0;
    SZero.fleet.ops.pools["pool-private"].exhausted = true;
    const CZ = ovCtx(SZero, RR, "#/hosts/scm");
    const hZ = page(CZ, "#/hosts/scm");
    clean(hZ, "#903 全规格 0 余量");
    has(hZ, "节点/池余量已满，需先关机或换人");
    ok(!/data-kind="open" data-pool="pool-private"/.test(hZ), "全 0 余量不可渲染可点击 open");
    ok(!/data-kind="open" data-pool="pool-private"/.test(run(CZ, 'givePicker("NEWBIE")')), "givePicker 同步隐藏全 0 余量池");
    const ndZ = drw(CZ, "#/hosts/scm/new/pool-private");
    has(ndZ, "节点/池余量已满，需先关机或换人", "newDrawer 在平台满时应展示禁用原因");
    ok(/data-kind="open" data-pool="pool-private"[^>]*disabled/.test(ndZ), "newDrawer 在平台满时应禁用选人按钮");
    const nd4 = drw(C4, "#/hosts/scm/new/pool-private");
    has(nd4, "已达配额上限，需先关机或换人", "newDrawer 在配额满时应展示禁用原因");
    ok(/data-kind="open" data-pool="pool-private"[^>]*disabled/.test(nd4), "newDrawer 在配额满时应禁用选人按钮");

    // 4. 剩余可开卡数按 min(剩余配额卡数, 平台可用卡数) 封顶：前端只消费后端 avail_gpus（即使 specs 被篡改也不重复重算）
    const SCap = clone(SEmpty);
    SCap.fleet.ops.pools["pool-private"].specs = [
      {specificationId: "s1", specificationName: "priv-1GPU", quantityAvailable: 9, specificationAmount: 9, isSchedule: 0, queueNum: 0},
    ];
    SCap.fleet.ops.pools["pool-private"].avail_gpus = 1;
    SCap.fleet.ops.pools["pool-private"].exhausted = false;
    const CC = ovCtx(SCap, RR, "#/hosts/scm");
    const hC = page(CC, "#/hosts/scm");
    clean(hC, "#903 min(配额剩, 平台空)");
    has(hC, 'data-kind="open" data-pool="pool-private"', "有余量时应可开");
    has(hC, "还能开 1 卡；端口自动挑", "剩余提示应只消费后端 avail_gpus 并按 min(3, 1)=1 卡封顶");
    has(tips(hC), "配额剩 3 卡，平台当前空 1 卡");
    has(run(CC, 'givePicker("NEWBIE")'), "还能开 1 卡 · 端口自动挑");

    // 5. 从未查询过平台余量（pools_t = null, specs = []）：不误拦，按配额剩余展示
    const SNever = clone(SEmpty);
    SNever.fleet.ops.pools_t = null;
    SNever.fleet.ops.pools["pool-private"].avail_gpus = null;
    SNever.fleet.ops.pools["pool-private"].exhausted = false;
    const CN = ovCtx(SNever, RR, "#/hosts/scm");
    const hN = page(CN, "#/hosts/scm");
    has(hN, 'data-kind="open" data-pool="pool-private"', "未查过平台余量时不应误拦 + 开新的");
    has(hN, "还能开 3 卡；端口自动挑");
  });
  ta("overview", "#901 平台服务器详情抽屉（srvDrawer）与关机拦截区的「撤回常驻」直达入口及权限边界", async () => {
    const mkSnap = ({pool = null, hostPool = null, running = [], waiting = [], hostErr = null, regs = [], includeHost = true} = {}) => {
      const S = JSON.parse(JSON.stringify(OV));
      S.pool = pool;
      S.regs = regs;
      const srv = {
        id: "srv-hosted", holder: "PERSON2", job: "PERSON2", label: "srv-hosted", ssh: "root@10.0.0.91", port: 15091,
        pool: "pool-public", public: true, state: "idle", last: S.generated - 30, started: S.generated - 3600,
        lease_end: S.generated + 86400 * 3, sample: {state: "idle", gpus: [{i: 0, name: "RTX 4090", used: 0, total: 24576, util: 0}], work: []},
        guard: {status: "worker", on: false},
        manage: {on: false, auto: false, opt_out: false, hosted: true, account: "bob", can_toggle: false, worker_up: true, state: "hosted", blocked: false, why: "已在主机清单 [[hosts]] 单独配置"},
      };
      S.fleet.servers = [...(S.fleet.servers || []).filter(x => x.id !== "srv-hosted"), srv];
      S.hosts = (S.hosts || []).filter(x => x.id !== "srv-hosted");
      if (includeHost) {
        S.hosts.push({
          id: "srv-hosted", label: "91（PERSON2）", worker_up: !hostErr, error: hostErr, log: [], done: [],
          pool_id: hostPool ? hostPool.id : null, pool_label: hostPool ? hostPool.label : null,
          caps: {source: "config", tenancy: "shared", link: "ssh", home: ["shared", "/data/me/labmon"]},
          status: hostErr ? null : {t: S.generated - 10, info: {gpus: [{i: 0, uuid: "GPU-H", name: "RTX 4090", used: 0, total: 24576, util: 0}]}, running, waiting, external: []},
        });
      }
      return S;
    };

    // 1. 内网管理员 + 算力池全删空（pool=null）+ 空闲：srvDrawer 直接展示可点「撤回常驻」，关机弹窗提前拦截并引导，确认后 POST api/fleet/demote
    const SFree = mkSnap({pool: null});
    const A = accCtx(SFree, ADMIN_ME, "#/hosts/scm");
    run(A, `POSTED = []; COLLECTED = 0; collectNow = async () => { COLLECTED++; };`);
    A.fetch = (u, o) => {
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({id: "srv-hosted", msg: "已撤回 srv-hosted 的常驻主机登记（恢复按组内服务器管理）"})});
    };
    const dFree = drw(A, "#/hosts/scm/srv/srv-hosted");
    clean(dFree, "#901 srvDrawer 可撤回常驻");
    has(dFree, 'data-dem="ask" data-id="srv-hosted" data-where="srv"', "空池空闲时 srvDrawer 应展示可点的撤回常驻按钮");
    // 关机弹窗应提前拦截常驻主机并禁用关机提交
    run(A, `fopAct("offpick", {ids: ["srv-hosted"]})`);
    const dOff = el(A, "drwp").innerHTML;
    clean(dOff, "#901 srvDrawer 关机常驻拦截弹窗");
    has(dOff, "点击「撤回常驻」", "不在算力池时的关机弹窗应指引在当前抽屉点击撤回常驻");
    ok(/data-fop="offgo"[^>]*disabled/.test(dOff), "已登记常驻的组内服务器在关机弹窗中应禁用确认关机按钮");
    // 换人/换节点向导同步拦截常驻主机并禁用提交
    run(A, `FWIZ = {kind: "swap", sid: "srv-hosted", pool: "pool-public", person: "NEWBIE", spec: null, ack: false, newp: "", adv: false, pv: {items: [{code: "port", item: "端口", ok: true, note: "15091"}]}}; render(false);`);
    const dWiz = el(A, "drwp").innerHTML;
    has(dWiz, "点击「撤回常驻」撤回常驻登记，再换人");
    ok(/data-fop="wizgo"[^>]*disabled/.test(dWiz), "换人向导应禁用已登记常驻主机的提交按钮");
    run(A, `FWIZ = null;`);
    // 点击撤回常驻 -> 弹出 popConfirm（绑定当前路由，切换抽屉自动关闭）-> 重新打开后确认提交 POST api/fleet/demote
    run(A, `nav("#/hosts/scm/srv/srv-hosted")`);
    run(A, `fleetDemoteAct("ask", {id: "srv-hosted", where: "srv"})`);
    ok(run(A, 'POP?.k === "dem-srv" && POP?.route === "#/hosts/scm/srv/srv-hosted"'), "srvDrawer 撤回浮窗应绑定当前路由");
    run(A, `nav("#/hosts/scm")`);
    ok(run(A, "POP") === null, "关闭/切换抽屉时应自动关闭已打开的 dem-srv 确认浮窗");
    run(A, `nav("#/hosts/scm/srv/srv-hosted")`);
    run(A, `fleetDemoteAct("ask", {id: "srv-hosted", where: "srv"})`);
    const dAsk = el(A, "drwp").innerHTML;
    clean(dAsk, "#901 srvDrawer 撤回常驻确认弹窗");
    has(dAsk, 'data-dem="go" data-id="srv-hosted" data-where="srv"');
    has(dAsk, "撤回常驻主机");
    await run(A, `fleetDemoteAct("go", {id: "srv-hosted", where: "srv"})`);
    const demReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/demote')");
    ok(demReq && demReq[1]?.id === "srv-hosted", "应提交 POST api/fleet/demote：" + JSON.stringify(demReq));
    ok(run(A, "COLLECTED") >= 1, "撤回成功后应触发快照刷新");
    const dAfter = el(A, "drwp").innerHTML;
    has(dAfter, "已撤回 srv-hosted 的常驻主机登记", "srvDrawer 应展示撤回成功回执");
    ok(!dAfter.includes('data-dem="ask"'), "撤回成功后按钮应收起");

    // 2. 内网管理员 + 仍在算力池中：置灰禁用「撤回常驻」并附「编辑算力池」直达入口，关机弹窗同步附直达链接
    const SPool = mkSnap({
      pool: {pools: [{id: "a100", label: "A100 池", hosts: [{id: "srv-hosted"}]}]},
      hostPool: {id: "a100", label: "A100 池"},
    });
    const AP = accCtx(SPool, ADMIN_ME, "#/hosts/scm");
    const dPool = drw(AP, "#/hosts/scm/srv/srv-hosted");
    clean(dPool, "#901 srvDrawer 仍在算力池中");
    ok(!dPool.includes('data-dem="ask"'), "仍在算力池中不可渲染可点撤回按钮");
    has(dPool, "仍在算力池「A100 池」中，请先移出算力池后再撤回常驻");
    has(dPool, 'data-drw="#/pool/edit/a100"', "仍在算力池中应附去编辑该池直达按钮");
    run(AP, `fopAct("offpick", {ids: ["srv-hosted"]})`);
    const dOffPool = el(AP, "drwp").innerHTML;
    has(dOffPool, "仍在算力池「A100 池」中");
    has(dOffPool, 'data-drw="#/pool/edit/a100"');
    ok(/data-fop="offgo"[^>]*disabled/.test(dOffPool));

    // 3. 内网管理员 + 不在池但有在跑/排队任务、未完成登记队列或离线不可核实：置灰禁用并附原因
    const SRun = mkSnap({running: [{name: "j1"}], waiting: [{name: "j2"}]});
    const dRun = drw(accCtx(SRun, ADMIN_ME, "#/hosts/scm"), "#/hosts/scm/srv/srv-hosted");
    ok(!dRun.includes('data-dem="ask"'));
    has(dRun, "主机上仍有 1 个在跑 / 1 个排队 任务，暂不可撤回常驻");
    const SReg = mkSnap({regs: [{host: "srv-hosted", stale: false, queues: [{root: "/r", jobs: "q.txt", empty: false, sleeping: false}]}]});
    const dReg = drw(accCtx(SReg, ADMIN_ME, "#/hosts/scm"), "#/hosts/scm/srv/srv-hosted");
    ok(!dReg.includes('data-dem="ask"'));
    has(dReg, "主机上仍有 1 条未完成登记队列，暂不可撤回常驻");
    const SErr = mkSnap({hostErr: "ssh timeout"});
    const dErr = drw(accCtx(SErr, ADMIN_ME, "#/hosts/scm"), "#/hosts/scm/srv/srv-hosted");
    ok(!dErr.includes('data-dem="ask"'));
    has(dErr, "无法读取主机任务状态（离线或采集失败），暂不可撤回常驻");

    // 4. 公网管理员（即便 ops=true）：置灰禁用并提示仅内网可操作，关机拦截提示标明须在内网入口撤回
    const PUB = accCtx(SFree, {...ADMIN_ME, entry: "public", ops: true}, "#/hosts/scm");
    const dPub = drw(PUB, "#/hosts/scm/srv/srv-hosted");
    clean(dPub, "#901 公网管理员 srvDrawer");
    ok(!dPub.includes('data-dem="ask"'), "公网管理员不可点击撤回常驻");
    has(dPub, "仅内网管理员入口可撤回常驻登记");
    run(PUB, `fopAct("offpick", {ids: ["srv-hosted"]})`);
    const dPubOff = el(PUB, "drwp").innerHTML;
    has(dPubOff, "请先在内网入口的当前抽屉「调度接入」处撤回常驻登记，再关机");
    ok(/data-fop="offgo"[^>]*disabled/.test(dPubOff));

    // 5. 普通用户（即便本人持有）：绝不展示撤回常驻按钮或提示
    const SUser = mkSnap({pool: null});
    SUser.fleet.scope = "self";
    const U = accCtx(SUser, {...OWNER_ME, admin: false, fleet_person: "PERSON2"}, "#/hosts/scm");
    const dUser = drw(U, "#/hosts/scm/srv/srv-hosted");
    clean(dUser, "#901 普通用户 srvDrawer");
    ok(!dUser.includes("撤回常驻") && !dUser.includes("data-dem"), "普通用户绝不可见撤回常驻入口");

    // 6. 仅 (ssh,port) 撞车但 D.hosts 无同 id 主机时，不误展示撤回按钮
    const SNoHost = mkSnap({includeHost: false});
    const dNoHost = drw(accCtx(SNoHost, ADMIN_ME, "#/hosts/scm"), "#/hosts/scm/srv/srv-hosted");
    ok(!dNoHost.includes("撤回常驻"), "D.hosts 无同 id 主机时不得误展示撤回常驻");
  });
  t("overview", "#907 升格入池的组内 SCM 常驻主机：预备续租、worker 节、续租确认 affects/lossNote 与保活分组；未入池他人机不误展", () => {
    const clone = x => JSON.parse(JSON.stringify(x));
    const S = structuredClone(OV);
    // 将 srv-e 改造为升格入池的组内 SCM 常驻主机；保留 srv-d 作为未入池、未借用的普通组内他人机对照
    const sc = S.fleet.servers.find(x => x.id === "srv-e");
    const sd = S.fleet.servers.find(x => x.id === "srv-d");
    ok(sc && sd, "快照需含 srv-e 与 srv-d");
    Object.assign(sc, {
      promoted: true,
      state: "job",
      error: null,
      down: null,
      reserve: null,
      guard: {on: false, status: "worker"},
      manage: {on: false, auto: false, opt_out: false, hosted: true, can_toggle: false, worker_up: true, state: "hosted", blocked: false, why: "已在主机清单 [[hosts]] 单独配置"},
      work: [{kind: "job", label: "alpha_train_s1"}],
    });
    const baseH = clone(S.hosts.find(h => h.id === "srv-a"));
    const promoH = Object.assign(baseH, {
      id: "srv-e",
      label: "srv-e（算力池常驻）",
      platform_kind: "scm",
      platform: {job: sc.job || sc.holder, fleet_id: "srv-e"},
      pool_id: "shared-a100",
      pool_label: "共有算力池",
      pool_exclusive: true,
      borrow: null,
      renew: null,
      caps: {...baseH.caps, source: "hosts", platform_ops: "scm", keepalive: "own", pool: "shared-a100"},
    });
    S.hosts.push(promoH);

    const C = ovCtx(S, RR, "#/hosts/scm");
    // 1. 主机页与主机抽屉展示「预备续租」
    const hp = page(C, "#/host/srv-e");
    clean(hp, "#907 升格主机页");
    has(hp, 'data-fop="rpop" data-kind="reserve" data-id="srv-e"', "升格主机页应展示预备续租按钮");
    const hdrw = drw(C, "#/host-drw/srv-e");
    clean(hdrw, "#907 升格主机抽屉");
    has(hdrw, 'data-fop="rpop" data-kind="reserve" data-id="srv-e"', "升格主机抽屉应展示预备续租按钮");

    // 2. 平台服务器抽屉：展示「预备续租」与 worker 节，隐藏「借来用」「开保活」
    const sdrw = drw(C, "#/hosts/scm/srv/srv-e");
    clean(sdrw, "#907 升格平台服务器抽屉");
    has(sdrw, 'data-fop="rpop" data-kind="reserve" data-id="srv-e"', "平台服务器抽屉应展示预备续租按钮");
    has(sdrw, "<b>worker</b>", "平台服务器抽屉应展示 worker 节");
    has(sdrw, 'href="#/host/srv-e"', "worker 节应链接到主机页");
    ok(!sdrw.includes('data-fop="bpick"') && !sdrw.includes('data-fop="ka"'), "升格常驻机抽屉不应显示借来用或开保活按钮");

    // 3. 续租确认弹窗 renewAsk：完整展示 affects、lossNote（含续租完先不恢复放行）及拉起 worker 流程说明
    const ask = run(C, '(() => { POP = {k: "renew", id: "srv-e", ack: false}; const s = renewAsk(srvById("srv-e")); POP = null; return s; })()');
    clean(ask, "#907 升格续租确认");
    has(ask, "等 ssh、拉起 worker", "续租确认应写拉起 worker 而非开保活");
    has(ask, "丢掉", "续租确认结论应含不可自愈本地文件提示");
    has(ask, "管整台主机：", "续租确认细节应展示 affects 任务影响");
    has(ask, "续租完先不恢复放行", "续租确认细节应展示 lossNote（hold: true）");

    // 4. 批量续租抽屉与自动运维抽屉：续租列表提示本地盘不可自愈，保活守护归入 worker 托管保活分组
    const rdrw = drw(C, "#/hosts/scm/renew/srv-e");
    has(rdrw, "逐台停旧重开并恢复保活或 worker", "批量续租抽屉副标题应精简且写明恢复流程");
    has(rdrw, "续租完先不恢复放行", "批量续租抽屉应展示升格机不可自愈本地盘提示");
    const aodrw = drw(C, "#/hosts/scm/auto");
    has(aodrw, "worker 在管保活，不用守护", "自动运维抽屉应将升格机归入 worker 托管保活");
    ok(!aodrw.includes('data-gd="srv-e"'), "升格机不应出现组内保活守护开关");

    // 5. 反向红线断言：未入池、未借用的普通组内他人机 srv-d 严禁误展预备续租、worker 节或 affects/lossNote
    const plainDrw = drw(C, "#/hosts/scm/srv/srv-d");
    clean(plainDrw, "#907 普通组内他人机抽屉");
    ok(!plainDrw.includes('data-kind="reserve"'), "未入池他人机严禁误展预备续租");
    ok(!plainDrw.includes("<b>worker</b>"), "未入池他人机严禁误展 worker 节");
    const plainAsk = run(C, '(() => { POP = {k: "renew", id: "srv-d", ack: false}; const s = renewAsk(srvById("srv-d")); POP = null; return s; })()');
    has(plainAsk, "ssh 上去开保活", "未入池他人机续租确认应维持开保活流程");
    ok(!plainAsk.includes("管整台主机：") && !plainAsk.includes("续租完先不恢复放行"), "未入池他人机续租确认严禁混入 affects 或 lossNote");

    // 6. 异 ID 旧配置兼容（h.id="gpu-pool-1" ↔ s.id="srv-e"）：renewChip / hostDot / hostDrawer / srvDrawer RERR 与 offAsk/offGo/wizForm 拦截
    const S2 = clone(OV);
    const se2 = S2.fleet.servers.find(x => x.id === "srv-e");
    Object.assign(se2, {
      promoted: true,
      host_id: "gpu-pool-1",
      state: "job",
      error: null,
      down: null,
      reserve: null,
      guard: {on: false, status: "worker"},
      manage: {on: false, auto: false, opt_out: false, hosted: true, can_toggle: false, worker_up: true, state: "hosted", blocked: false, why: "已在主机清单 [[hosts]] 单独配置"},
      work: [{kind: "job", label: "alpha_train_s1"}],
    });
    const baseH2 = clone(S2.hosts.find(h => h.id === "srv-a"));
    const aliasH = Object.assign(baseH2, {
      id: "gpu-pool-1",
      label: "异ID常驻机",
      platform_kind: "scm",
      platform: {job: se2.job || se2.holder, fleet_id: "srv-e"},
      pool_id: "shared-a100",
      pool_label: "共有算力池",
      pool_exclusive: true,
      borrow: null,
      renew: null,
      caps: {...baseH2.caps, source: "hosts", platform_ops: "scm", keepalive: "own", pool: "shared-a100"},
    });
    S2.hosts.push(aliasH);
    const C2 = ovCtx(S2, RR, "#/hosts/scm");
    // 6a. 续租进行中 / 续租出错停下：op.ids=["srv-e"] 正确映射到 gpu-pool-1 的 renewChip 与 hostDot
    const opRes = run(C2, `(() => {
      const h = D.hosts.find(e => e.id === "gpu-pool-1");
      D.fleet.ops.op = {kind: "renew", active: true, error: null, ids: ["srv-e"], steps: [], servers: {}};
      const cAct = renewChip(h), dAct = hostDot(h);
      D.fleet.ops.op = {kind: "renew", active: false, error: "boom", ids: ["srv-e"], steps: [], servers: {"srv-e": {up: true}}};
      const cErr = renewChip(h), dErr = hostDot(h);
      D.fleet.ops.op = null;
      return [cAct, dAct, cErr, dErr];
    })()`);
    has(opRes[0], "续租中", "异 ID 升格机续租进行中应显示续租中徽章");
    ok(opRes[1] === "var(--warn)", "异 ID 升格机续租进行中 hostDot 应为警告黄：" + opRes[1]);
    has(opRes[2], "续租停下", "异 ID 升格机续租停下应显示续租停下徽章");
    ok(opRes[3] === "var(--bad)", "异 ID 升格机续租出错停下 hostDot 应为错误红：" + opRes[3]);
    // 6b. hostDrawer「更多 ▾」→「平台与运维」链接指向 srv.id（srv-e）而非 gpu-pool-1
    drw(C2, "#/host-drw/gpu-pool-1");
    const hd2 = run(C2, '(() => { POP = {k: "menu:host-more", id: "gpu-pool-1"}; const s = hostDrawer("gpu-pool-1"); POP = null; return s; })()');
    has(hd2, 'data-drw="#/hosts/scm/srv/srv-e"', "异 ID 升格机 hostDrawer 平台与运维按钮应指向 #/hosts/scm/srv/srv-e");
    ok(!hd2.includes('data-drw="#/hosts/scm/srv/gpu-pool-1"'), "绝不可生成失效的 #/hosts/scm/srv/gpu-pool-1");
    // 6c. srvDrawer 展示挂在 RERR["gpu-pool-1"] 的预备续租错误
    const sdErr = run(C2, `(() => { RERR["gpu-pool-1"] = "预备续租失败示例"; const s = srvDrawer("srv-e"); delete RERR["gpu-pool-1"]; return s; })()`);
    has(sdErr, "预备续租失败示例", "异 ID 升格机 srvDrawer 应展示 RERR[h.id] 报错");
    // 6d. 升格机 state="job" 时关机/换人前端与后端 fleetops._need_ack 一致阻断，并链到主机详情 #/host-drw/gpu-pool-1
    const offRes = run(C2, `(() => {
      const x = srvById("srv-e");
      POP = {k: "off", id: "srv-e", ack: true};
      const a = offAsk(x), g = offGo(x);
      POP = null;
      FWIZ = {kind: "swap", sid: "srv-e", pool: x.pool, person: "NEWBIE", spec: null, pv: {items: [{code: "quota", item: "配额", ok: true, note: "可开"}]}, ack: true};
      const w = wizForm();
      FWIZ = null;
      return [a, g, w];
    })()`);
    has(offRes[0], "先在<a href=\"#/host-drw/gpu-pool-1\"", "升格机在跑时 offAsk 应提示先去主机详情暂停队列");
    ok(/data-fop="offgo"[^>]*disabled/.test(offRes[1]), "升格机在跑时即便 ack=true，offGo 也必须禁用");
    has(offRes[2], "这台 worker 还有任务在跑", "升格机在跑时 swap 向导应触发 busyMine 阻断");
    has(offRes[2], 'data-drw="#/host-drw/gpu-pool-1"', "swap 向导阻断提示应链到异 ID 对应的主机详情抽屉");
    ok(/data-fop="wizgo"[^>]*disabled/.test(offRes[2]), "升格机在跑时 swap 提交按钮必须禁用");
  });

  t("overview", "#908 算力池优雅自动续租：全阶段标签、算力池/自动运维开关校验、XSS与越界时间对抗", () => {
    const OV908 = JSON.parse(JSON.stringify(OV));
    const now = OV908.generated;
    const end = now + 8 * 3600;
    const pid0 = OV908.pool?.pools?.[0]?.id || "pool";
    OV908.fleet.ops.auto_renew = {
      enabled: false, pool_enabled: true, window_h: 24, drain_h: 2,
      force_warn_min: 60, grace_stop_min: 40, force_renew_min: 30,
      ignore_mine_lw: false,
      skip: {"srv-b": {lease_end: end, by: '<img src=x onerror=alert(1)>'}},
      tried: {}, grace_stop: {}, blocked: {},
    };
    const h0 = OV908.hosts[0];
    h0.lease_end = end;
    h0.pool_id = pid0;
    h0.renew = {
      stage: "deadline", mode: "deadline", state: "waiting", auto: true,
      deadline: end - 7200, drain_s: 7200, end,
      why: '截止前跑得完的照常放行 <script>alert(1)</script>',
    };
    if (OV908.pool?.pools?.[0]?.hosts?.length) {
      OV908.pool.pools[0].hosts[0].id = h0.id;
      OV908.pool.pools[0].hosts[0].online = true;
      OV908.pool.pools[0].hosts[0].returned = false;
    }
    const C9 = accCtx(OV908, {name: "boss", admin: true, ops: true, write: true, entry: "lan", lan: true, scopes: ["admin", "read", "project"]}, "#/");
    // 1. renewChip 全阶段标签验证（软截止控流 / 排空中等待在跑完 / 优雅停等待中 / 自动续租中 / 本期不续 / 待恢复放行）
    const cDl = run(C9, "renewChip(D.hosts[0])");
    has(cDl, "软截止控流", "deadline 阶段应渲染「软截止控流」");
    ok(!cDl.includes("<script>"), "renew.why 必须转义防 XSS");
    const cDr = run(C9, 'renewChip({...D.hosts[0], renew: {...D.hosts[0].renew, stage: "draining", mode: "drain"}})');
    has(cDr, "排空中等待在跑完", "draining 阶段应渲染「排空中等待在跑完」");
    const cGs = run(C9, 'renewChip({...D.hosts[0], renew: {...D.hosts[0].renew, stage: "grace_stop", mode: "drain"}})');
    has(cGs, "优雅停等待中", "grace_stop 阶段应渲染「优雅停等待中」");
    const cRn = run(C9, 'renewChip({...D.hosts[0], renew: {...D.hosts[0].renew, stage: "renewing"}})');
    has(cRn, "自动续租中", "renewing 阶段应渲染「自动续租中」");
    const cSk = run(C9, 'renewChip({id: "srv-b", lease_end: D.hosts[0].lease_end})');
    has(cSk, "本期不续", "skip 命中应渲染「本期不续」");
    ok(!cSk.includes("<img"), "skip.by 必须转义防 XSS");
    // 2. 越界 deadline=1e15、布尔输入与原型链 stage="toString" 对抗：不输出 NaN-NaN 且不泄漏原型文本
    const cBadTs = run(C9, 'renewChip({...D.hosts[0], renew: {stage: "draining", mode: "drain", deadline: 1e15, drain_s: true, why: "ok"}})');
    ok(!cBadTs.includes("NaN"), "越界时间戳与布尔 drain_s 严禁泄露 NaN：" + cBadTs);
    const cProto = run(C9, 'renewChip({...D.hosts[0], renew: {stage: "toString", why: "ok"}})');
    has(cProto, "预备续租", "未知或原型链 stage 应安全回退「预备续租」");
    ok(!cProto.includes("native code"), "原型链 stage 严禁泄露 native code");
    const cPrim = run(C9, 'renewChip({...D.hosts[0], renew: "broken"})');
    ok(cPrim === "", "畸形非对象 renew 应安全返回空串而非崩溃");
    // 3. 算力池页 poolRackCard 复用 renewChip 渲染阶段标签
    const pHtml = page(C9, "#/pool");
    clean(pHtml, "pool page with renew stage");
    has(pHtml, "软截止控流", "算力池机架卡应复用 renewChip 展示「软截止控流」");
    // 4. 自动运维抽屉：pool_auto_renew 开关 + drain_h / grace_stop_min 联动校验
    const ad = drw(C9, "#/hosts/scm/auto");
    clean(ad, "autoOpsDrawer #908");
    ok(!ad.includes('class="ao-tags"'), "登录态正常时不渲染顶部重复状态标签条");
    has(ad, "算力池优雅自动续租", "自动运维抽屉应展示算力池优雅自动续租区块");
    fire(C9, "input", {dataset: {acnum: "grace_stop_min"}, value: "20"});
    ok(run(C9, 'autoCheck().errs.some(e => e.includes("强续前优雅停不能小于临期强续门槛"))'), "grace_stop_min < force_renew_min 应拦截");
    fire(C9, "input", {dataset: {acnum: "grace_stop_min"}, value: "70"});
    ok(run(C9, 'autoCheck().errs.some(e => e.includes("强续前优雅停不能大于临期强续预警"))'), "grace_stop_min > force_warn_min 应拦截");
    fire(C9, "input", {dataset: {acnum: "grace_stop_min"}, value: "40"});
    fire(C9, "input", {dataset: {acnum: "auto_renew_drain_h"}, value: "30"});
    ok(run(C9, 'autoCheck().errs.some(e => e.includes("硬排空提前量"))'), "drain_h 超范围应拦截");
    fire(C9, "input", {dataset: {acnum: "auto_renew_drain_h"}, value: "3"});
    fire(C9, "change", {dataset: {acsw: "pool_auto_renew"}, checked: false});
    ok(run(C9, "autoPayload()?.pool_auto_renew === false && autoPayload()?.auto_renew_drain_h === 3"), "合法改动应生成含 pool_auto_renew 与 auto_renew_drain_h 的 payload");
    // 5. 算力池编辑抽屉 poolDrawer：支持显式开启/关闭/跟随全局
    const pd = drw(C9, "#/pool/edit/" + encodeURIComponent(pid0));
    clean(pd, "poolDrawer #908");
    has(pd, "池优雅自动续租", "算力池抽屉应展示「池优雅自动续租」选项");
    has(pd, 'data-pl="autorenew"', "算力池抽屉应包含池级自动续租分段按钮");
    run(C9, 'poolAct("autorenew", {v: "0"})');
    ok(run(C9, "PM?.form?.auto_renew === false"), "点击显式关闭应更新 PM.form.auto_renew=false");
    run(C9, 'poolAct("autorenew", {v: "1"})');
    ok(run(C9, "PM?.form?.auto_renew === true"), "点击显式开启应更新 PM.form.auto_renew=true");
    run(C9, 'poolAct("autorenew", {v: "auto"})');
    ok(run(C9, "PM?.form?.auto_renew === null"), "点击跟随全局应恢复 PM.form.auto_renew=null");
    // 6. 预审回归：池级 auto_renew 双向覆盖下 sessionMeta / skipRenewItem、skipBadge 越界零 NaN、finiteNum 空白串/数组拦截、普通用户非默认 drain_h=4
    ok(run(C9, 'finiteNum("   ") === null && finiteNum([1]) === null && safeTs([1]) === "" && safeTs(1e15) === ""'), "finiteNum/safeTs 必须拦截空白串、数组与越界时间戳");
    const sbBad = run(C9, '(() => { const saved = D.fleet.ops.auto_renew.skip; D.fleet.ops.auto_renew.skip = {"srv-z": {lease_end: 1e15, by: "adm"}}; const s = skipBadge({id: "srv-z", lease_end: 1e15}); D.fleet.ops.auto_renew.skip = saved; return s; })()');
    has(sbBad, "本期不续", "越界 lease_end 下 skipBadge 仍应渲染「本期不续」");
    ok(!sbBad.includes("NaN"), "skipBadge(1e15) 严禁泄露 NaN：" + sbBad);
    const ovBid = JSON.parse(JSON.stringify(OV908));
    ovBid.fleet.ops.session = {state: "none", logged_in: false, auto_relogin: false, relogin_state: "off"};
    ovBid.fleet.ops.auto_renew.enabled = false;
    ovBid.fleet.ops.auto_renew.pool_enabled = false;
    ovBid.fleet.ops.auto_recover = {enabled: false};
    ovBid.pool.pools[0].auto_renew = true;
    const C9On = accCtx(ovBid, {name: "boss", admin: true, ops: true, write: true, entry: "lan", lan: true, scopes: ["admin", "read", "project"]}, "#/");
    ok(run(C9On, "sessionMeta()?.barOn === true"), "全局 pool_enabled=false 但池显式 auto_renew=true 时顶栏必须提示未登录");
    ok(run(C9On, "skipRenewItem(D.hosts[0])?.label === '本期不续'"), "池显式 auto_renew=true 时应返回单机「本期不续」菜单项");
    const ovOff = JSON.parse(JSON.stringify(ovBid));
    ovOff.fleet.ops.auto_renew.pool_enabled = true;
    for (const p of ovOff.pool.pools) p.auto_renew = false;
    const C9Off = accCtx(ovOff, {name: "boss", admin: true, ops: true, write: true, entry: "lan", lan: true, scopes: ["admin", "read", "project"]}, "#/");
    ok(run(C9Off, "sessionMeta()?.barOn === false"), "全部池显式 auto_renew=false 且全局组内关闭时顶栏不应误报红条");
    ok(run(C9Off, 'skipRenewItem(D.hosts[0]) === null'), "池显式 auto_renew=false 时不应误展「本期不续」菜单项");
    const ovUsr = JSON.parse(JSON.stringify(OV908));
    ovUsr.fleet = null;
    ovUsr.hosts[0].renew = {stage: "draining", mode: "drain", state: "waiting", auto: true, end, deadline: end - 14400, drain_s: 14400, why: "排空中"};
    const C9Usr = accCtx(ovUsr, {name: "alice", admin: false, ops: false, write: false, entry: "lan", lan: true, scopes: ["read"]}, "#/");
    has(run(C9Usr, "renewChip(D.hosts[0])"), "到期前 4 小时", "普通用户视图（D.fleet=null）下非默认 drain_h=4 必须展示「到期前 4 小时」");
    const ovUsrNoDs = JSON.parse(JSON.stringify(ovUsr));
    delete ovUsrNoDs.hosts[0].renew.drain_s;
    const C9Usr2 = accCtx(ovUsrNoDs, {name: "alice", admin: false, ops: false, write: false, entry: "lan", lan: true, scopes: ["read"]}, "#/");
    has(run(C9Usr2, "renewChip(D.hosts[0])"), "到期前 4 小时", "缺 drain_s 但有 end/deadline 时也应按差值推算「到期前 4 小时」");
    // 7. 终审第 2 轮 P2 回归：后端权威 enabled_by_id / any_enabled 覆盖单机 [[hosts]].auto_renew=true，与 grace_stop_min > auto_renew_h * 60 前端校验
    const ovHostOvr = JSON.parse(JSON.stringify(ovOff));
    ovHostOvr.fleet.ops.auto_renew.enabled = false;
    ovHostOvr.fleet.ops.auto_renew.pool_enabled = false;
    ovHostOvr.fleet.ops.auto_renew.any_enabled = true;
    ovHostOvr.fleet.ops.auto_renew.enabled_by_id = {[h0.id]: true, "srv-off": false};
    const C9HostOvr = accCtx(ovHostOvr, {name: "boss", admin: true, ops: true, write: true, entry: "lan", lan: true, scopes: ["admin", "read", "project"]}, "#/");
    ok(run(C9HostOvr, "sessionMeta()?.barOn === true"), "全局与池全关但单机覆盖 any_enabled=true 时顶栏必须提示未登录");
    ok(run(C9HostOvr, "skipRenewItem(D.hosts[0])?.label === '本期不续'"), "权威 enabled_by_id 为 true 时必须返回「本期不续」");
    ok(run(C9HostOvr, 'skipRenewItem({id: "srv-off", lease_end: D.hosts[0].lease_end}) === null'), "权威 enabled_by_id 为 false 时不应返回「本期不续」");
    ok(run(C9HostOvr, 'skipRenewItem({id: "toString", lease_end: D.hosts[0].lease_end}) === null'), "enabled_by_id 必须防原型链属性穿透");
    drw(C9HostOvr, "#/hosts/scm/auto");
    fire(C9HostOvr, "input", {dataset: {acnum: "auto_renew_h"}, value: "1"});
    fire(C9HostOvr, "input", {dataset: {acnum: "auto_renew_drain_h"}, value: "0.5"});
    fire(C9HostOvr, "input", {dataset: {acnum: "force_warn_min"}, value: "300"});
    fire(C9HostOvr, "input", {dataset: {acnum: "grace_stop_min"}, value: "120"});
    ok(run(C9HostOvr, 'autoCheck().errs.some(e => e.includes("强续前优雅停不能大于温和自动续租窗口"))'), "grace_stop_min > auto_renew_h * 60 必须被前端 autoCheck 拦截");
  });

  t("overview", "C-11 仅开启自动抢卡且无常驻托管续租/拉起时首页仍展示平台登录失效提示（双语）", () => {
    const ovGrab = JSON.parse(JSON.stringify(OV));
    ovGrab.fleet.ops.session = {state: "expired", logged_in: false, auto_relogin: false, relogin_state: "off", lost_why: "登录态已过期"};
    ovGrab.fleet.ops.auto_renew = {enabled: false, pool_enabled: false, any_enabled: false, skip: {}, tried: {}};
    ovGrab.fleet.ops.auto_recover = {enabled: false, skip: {}, tried: {}, cooldown: {}};
    ovGrab.fleet.ops.grab = {counts: {waiting: 1, running: 0, paused: 0, attention: 0}, by_sid: {}};
    const OG = ovCtx(ovGrab, RR, "#/");
    run(OG, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(run(OG, "sessionMeta()?.autoOn === true && sessionMeta()?.barOn === true"), "仅开自动抢卡且登录失效时应触发首页告警");
    const hZh = el(OG, "view").innerHTML;
    has(hZh, 'class="lanbar bad" id="sessbar"');
    has(hZh, "自动抢卡已暂停");
    // 英文无中文残留
    run(OG, 'setLangPref("en"); render(true)');
    const hEn = el(OG, "view").innerHTML;
    has(hEn, "Auto-Grab paused");
    // 仅运行中抢卡任务同样纳入
    const ovGrabRun = JSON.parse(JSON.stringify(ovGrab));
    ovGrabRun.fleet.ops.grab.counts = {waiting: 0, running: 1, paused: 0, attention: 0};
    const OGR = ovCtx(ovGrabRun, RR, "#/");
    run(OGR, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]};');
    ok(run(OGR, "sessionMeta()?.autoOn === true && sessionMeta()?.autoLabel === '自动抢卡'"), "仅运行中抢卡任务也应纳入 autoOn");
    // 普通用户绝不展示
    const OGU = ovCtx(ovGrab, RR, "#/");
    run(OGU, 'ME = {name: "amy", admin: false, ops: false, write: false}; render(true)');
    ok(!el(OGU, "view").innerHTML.includes('id="sessbar"'), "普通用户不应展示平台登录告警");
    // state=none 且仅开自动抢卡也必须提示
    const ovGrabNone = JSON.parse(JSON.stringify(ovGrab));
    ovGrabNone.fleet.ops.session = {state: "none", logged_in: false, auto_relogin: false, relogin_state: "off"};
    const OGN = ovCtx(ovGrabNone, RR, "#/");
    run(OGN, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]};');
    ok(run(OGN, "sessionMeta()?.lost === true && sessionMeta()?.barOn === true"), "未登录且仅开自动抢卡时必须标 lost=true 并展示告警条");
  });
};

function makeStandaloneHostsSetup(ctx) {
  const {ovSrc, mkCtx, OV, RR, NOW, ADMIN_ME, page, OWNER_ME} = ctx;
  return () => {
    const S = JSON.parse(JSON.stringify(OV));
    const baseH = JSON.parse(JSON.stringify(OV.hosts[0]));
    const ownExt = {...baseH, id: "mac-alice", label: "Alice 的 Mac", standalone: true, transport: "agent", platform_kind: "none",
      owner: "alice", host_kind: "personal", shared_count: 0, worker_up: true, lease_end: null, cpu_quota: 6, mem_quota_gb: 24, mps_vram_gb: 16, allow_shared_gpu: false,
      caps: {...baseH.caps, link: "agent", home: ["local", "mac-alice"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      work_disk: {root: "/Users/alice/work", total: 500 * 2 ** 30, free: 180 * 2 ** 30, work_b: 20 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    const adminExt = {...baseH, id: "mac-admin", label: "管理员 Mac", standalone: true, transport: "agent", platform_kind: "none",
      owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, worker_up: true, lease_end: null, cpu_quota: 6, mem_quota_gb: 24, mps_vram_gb: 16, allow_shared_gpu: false,
      caps: {...baseH.caps, link: "agent", home: ["local", "mac-admin"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      work_disk: {root: "/Users/admin/work", total: 500 * 2 ** 30, free: 180 * 2 ** 30, work_b: 20 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    const pubExt = {...baseH, id: "lab-fix-1", label: "实验室固定机-1", standalone: true, transport: "ssh", platform_kind: "other",
      owner: null, host_kind: "public", shared_count: 0, worker_up: false, error: null, lease_end: NOW + 12 * 3600, cpu_quota: 16, mem_quota_gb: 64, vram_quota_gb: 24, allow_shared_gpu: true,
      caps: {...baseH.caps, link: "ssh", home: ["local", "lab-fix-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
      work_disk: {root: "/data/work", total: 1000 * 2 ** 30, free: 400 * 2 ** 30, work_b: 50 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    S.hosts = [adminExt, pubExt];

    const calls = [];
    const adminApiHosts = {hosts: [
      {id: "mac-admin", standalone: true, transport: "agent", owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, users: [ADMIN_ME.name]},
      {id: "lab-fix-1", standalone: true, transport: "ssh", ssh: "lab@192.0.2.88", port: 2222, owner: null, host_kind: "public", shared_count: 0, users: ["alice", "bob", "charlie"]},
    ]};
    const userApiHosts = {hosts: [
      {id: "mac-alice", standalone: true, transport: "agent", owner: "alice", host_kind: "personal", shared_count: 0, users: ["alice"]},
      {id: "lab-fix-1", standalone: true, transport: "ssh", owner: null, host_kind: "public", shared_count: 0},
    ]};
    const mkFetch = (isAdm) => async (u, o) => {
      calls.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "api/hosts") return {ok: true, status: 200, json: async () => isAdm ? adminApiHosts : userApiHosts};
      if (u === "api/worker/stop") return {ok: true, status: 200, json: async () => ({rc: 0, msg: "已停止 worker"})};
      if (u === "api/worker/start") return {ok: true, status: 200, json: async () => ({rc: 0, out: "started"})};
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...(isAdm ? ADMIN_ME : {...OWNER_ME, name: "alice"}), colab: {balance: null, rate: null, active: null, updated: null, expire_at: null}})};
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, json: async () => ({days: 7, total_gpu_hours: 0, total_cu: 0, unrated_hours: 0, jobs_done: 0, jobs_failed: 0, jobs_running: 0, total_hours: 0, daily: [], specs: []})};
      if (u.startsWith("collect?")) return {ok: true, status: 202, json: async () => ({state: "done"})};
      if (u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(S)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };

    // 1. 管理员视角：侧栏顶层「总览 / 主机 / 算力池 / 共享盘」，折叠「主机」末含「+ 接入主机」，底部「管理」含「人员与账号」「记录」（#775）
    const A = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: {...ADMIN_ME, scopes: ["read", "project", "admin", "deploy"]}, fetch: mkFetch(true)});
    A.RR = RR;
    page(A, "#/");
    return {S, ownExt, pubExt, calls, mkFetch, A};
  };
}

function registerStandaloneHosts({ok, ta, clean, has, ovSrc, mkCtx, RR, run, el, drw, page, OWNER_ME}, setup) {
  ta("overview", "#448/#483 组内服务器侧栏平级子页、独立主机权限隔离、本人主机 worker 启停、Colab 子页与 #/me 收口", async () => {
    const {S, ownExt, pubExt, calls, mkFetch, A} = setup();
    await new Promise(r => setTimeout(r, 0));
    const aSide = el(A, "side").innerHTML;
    for (const [href, lbl] of [["#/hosts", "主机"], ["#/people", "人员与账号"]]) {
      has(aSide, `href="${href}"`, `管理员侧栏缺少 ${href}`);
      has(aSide, lbl, `管理员侧栏缺少 ${lbl}`);
    }
    ok(!aSide.includes('data-sec="host"'), "侧栏不再展开具体主机列表（#1377）");
    ok(!aSide.includes("#/fleet"), "侧栏不得残留旧 #/fleet 路由");
    // 统一主机页「独立主机」选项卡（#/hosts/custom）集中展示独立 SSH 与出站 Agent 主机
    const aCustom = page(A, "#/hosts/custom");
    await new Promise(r => setTimeout(r, 0));
    const aCustom2 = el(A, "view").innerHTML;
    clean(aCustom2, "#775 管理员独立主机选项卡");
    has(aCustom2, 'class="fsum usum"');
    has(aCustom2, "主动连 Agent");
    has(aCustom2, "lab@192.0.2.88:2222");
    has(aCustom2, 'data-hcard="custom"');
    has(aCustom2, 'data-go="#/host-drw/mac-admin"');
    ok(!aCustom2.includes('data-drw="#/host-drw/mac-admin"'), "独立主机卡片点击主区已打开抽屉，不应再渲染冗余「详情」按钮");
    // 全部主机选项卡（#/hosts）点击卡片主区统一展开主机详情抽屉（#780）
    const aAll = page(A, "#/hosts");
    clean(aAll, "#775 管理员全部主机选项卡");
    has(aAll, 'class="fsum usum"');
    has(aAll, 'data-hcard="hosts"');
    has(aAll, 'data-go="#/host-drw/mac-admin"');
    ok(!aAll.includes('data-drw="#/host-drw/mac-admin"'), "全部主机卡片点击主区已打开抽屉，不应再渲染冗余「详情」按钮");
    page(A, "#/");
    run(A, 'setHomeHostMode("card"); render(false)');
    await new Promise(r => setTimeout(r, 0));
    const aHome = el(A, "view").innerHTML;
    clean(aHome, "#448/#723 管理员总览独立主机（卡片模式）");
    ok(!aHome.includes('data-drw="#/ext/new">接入主机</button>'), "总览主机卡顶栏不再重复平铺接入主机按钮");
    has(el(A, "side").innerHTML, 'href="#/hosts"');
    ok(!aHome.includes('data-swk="open-stop"') && !aHome.includes('data-drw="#/ext/mac-admin"'), "总览卡片墙不再平铺编辑/共享/停 worker 按钮");
    has(aHome, 'data-wstart="lab-fix-1"', "管理员对离线公共机应保留唯一启动 worker 按钮");
    // 统一主机抽屉「细节」折叠含接入方式、防卡顿上限与公共机授权名单，且一级位与「更多 ▾」提供编辑与停 worker
    const admMacDrw = drw(A, "#/host-drw/mac-admin");
    await new Promise(r => setTimeout(r, 0));
    const admMacDrw2 = el(A, "drwp").innerHTML;
    has(admMacDrw2, 'data-drw="#/ext/mac-admin"', "抽屉一级位保留编辑配置入口");
    has(admMacDrw2, "出站 Agent"); has(admMacDrw2, "CPU ≤ 6 核"); has(admMacDrw2, "MPS ≤ 16 GiB"); has(admMacDrw2, "外部占卡暂停放行");
    has(run(A, '(() => { POP = {k: "menu:host-more", id: "mac-admin"}; const s = hostDrawer("mac-admin"); POP = null; return s; })()'), 'data-swk="open-stop"', "在线独立机抽屉「更多 ▾」应含停止 worker");
    // 停止 worker 二次确认调用 POST api/worker/stop（在抽屉内弹出确认浮窗）
    run(A, `standaloneWkAct("open-stop", "mac-admin")`);
    has(el(A, "drwp").innerHTML, "确认停止");
    await run(A, `standaloneWkAct("go-stop", "mac-admin")`);
    ok(calls.some(([u, b]) => u === "api/worker/stop" && b?.host === "mac-admin"), "应调用 POST api/worker/stop");
    const admPubDrw = drw(A, "#/host-drw/lab-fix-1");
    await new Promise(r => setTimeout(r, 0));
    const admPubDrw2 = el(A, "drwp").innerHTML;
    has(admPubDrw2, 'data-drw="#/ext/lab-fix-1"', "公共机抽屉保留编辑配置入口");
    has(admPubDrw2, "SSH 连接"); has(admPubDrw2, "外部占卡时共享放行"); has(admPubDrw2, "lab@192.0.2.88:2222");
    has(admPubDrw2, "开放给 3 人", "管理员抽屉显示开放人数");
    run(A, "closeDrw()");

    // 2. 普通用户视角（无平台服务器）：顶层「总览 / 主机」，折叠「主机」末含「+ 接入主机」，隐藏人员与账号且主机页隐藏「平台服务器」选项卡；公共固定机纯只读且绝不泄露 users
    const SU = JSON.parse(JSON.stringify(S));
    SU.hosts = [ownExt, pubExt];
    SU.fleet = null;
    SU.access = {own: ["proj-a"], hosts: ["mac-alice", "lab-fix-1"], pools: []};
    const uMe = {...OWNER_ME, name: "alice", admin: false, write: true, hosts: ["mac-alice", "lab-fix-1"], colab: {balance: null, rate: null, active: null, updated: null, expire_at: null}};
    const U = mkCtx(ovSrc, SU, {hash: "#/", filename: "overview.js", me: uMe, fetch: mkFetch(false)});
    U.RR = RR;
    page(U, "#/");
    await new Promise(r => setTimeout(r, 0));
    const uSide = el(U, "side").innerHTML;
    has(uSide, 'href="#/hosts"');
    ok(!uSide.includes('data-sec="host"'), "普通用户侧栏不再展开具体主机列表（#1377）");
    ok(!uSide.includes("#/fleet"), "普通用户侧栏不得残留任何 #/fleet 路由");
    ok(!uSide.includes("#/people"), "普通用户侧栏绝不能出现人员与账号");
    // 普通用户进入 #/hosts/custom 查看本人私有机与公共固定机，并保留接入主机入口
    const uCustom = page(U, "#/hosts/custom");
    has(el(U, "top").innerHTML + uCustom, 'data-drw="#/ext/new"', "普通用户在独立主机页保留接入主机入口");
    clean(uCustom, "#775 普通用户独立主机选项卡");
    has(uCustom, "mac-alice"); has(uCustom, "lab-fix-1");
    ok(!uCustom.includes("charlie"), "普通用户独立主机页不得泄露公共机 users 名单");
    const uScmEmpty = page(U, "#/hosts/scm");
    clean(uScmEmpty, "#775 普通用户无平台机直访 #/hosts/scm 空态");
    has(uScmEmpty, "你名下当前没有持有的平台服务器");
    // 0 台独立主机时 #/hosts/custom 渲染统一引导空态
    const SU0 = JSON.parse(JSON.stringify(SU));
    SU0.hosts = [];
    const U0 = mkCtx(ovSrc, SU0, {hash: "#/hosts/custom", filename: "overview.js", me: uMe, fetch: mkFetch(false)});
    const emptyCustom = page(U0, "#/hosts/custom");
    clean(emptyCustom, "#775 0 台独立主机空态");
    has(emptyCustom, 'class="hosts-empty"'); has(emptyCustom, "尚未接入独立主机"); has(emptyCustom, 'data-drw="#/ext/new"');
    page(U, "#/");
    run(U, 'setHomeHostMode("card"); render(false)');
    await new Promise(r => setTimeout(r, 0));
    const uHome = el(U, "view").innerHTML;
    clean(uHome, "#448/#723 普通用户总览独立主机（卡片模式）");
    has(uHome, ">个人</span>"); has(uHome, ">本机盘</span>");
    ok(!uHome.includes('data-drw="#/ext/mac-alice"') && !uHome.includes('data-drw="#/ext/share/mac-alice"') && !uHome.includes('data-swk="open-stop"'), "总览卡片墙不再平铺编辑/共享/停 worker");
    ok(!uHome.includes('data-drw="#/ext/lab-fix-1"'), "公共固定机绝不能给普通用户编辑按钮");
    ok(!uHome.includes("bob") && !uHome.includes("charlie"), "普通用户绝不能看到公共固定机 users 授权名单");
    // #483/#1109：普通用户在本人私有独立主机抽屉内编辑、共享、启停 worker，公共固定机严格无编辑/启停
    const uMacDrw = drw(U, "#/host-drw/mac-alice");
    has(uMacDrw, 'data-drw="#/ext/mac-alice"', "本人私有独立主机抽屉应允许编辑");
    has(uMacDrw, 'data-drw="#/ext/share/mac-alice"', "本人私有独立主机抽屉应提供快捷共享入口");
    has(run(U, '(() => { POP = {k: "menu:host-more", id: "mac-alice"}; const s = hostDrawer("mac-alice"); POP = null; return s; })()'), 'data-swk="open-stop" data-id="mac-alice"', "普通用户对本人在线私有独立机在抽屉「更多 ▾」应看到停止 worker");
    ok(!uHome.includes('data-wstart="lab-fix-1"') && !uHome.includes('data-id="lab-fix-1"'), "公共固定机绝不能给普通用户 worker 启停按钮");
    run(U, `standaloneWkAct("open-stop", "mac-alice")`);
    has(el(U, "drwp").innerHTML, "确认停止");
    calls.length = 0;
    await run(U, `standaloneWkAct("go-stop", "mac-alice")`);
    ok(calls.some(([u, b]) => u === "api/worker/stop" && b?.host === "mac-alice"), "普通用户停止本人主机应调用 POST api/worker/stop");
    // 本人私有独立主机未启动时，总览主机卡保留「启动 worker」，抽屉「更多 ▾」保留「启动 worker」（公网入口同样可用）
    run(U, `D.hosts[0].worker_up = false; ME.entry = "public"; render(false);`);
    has(el(U, "view").innerHTML, 'data-wstart="mac-alice"', "普通用户对本人未启动独立主机应看到启动 worker 按钮");
    drw(U, "#/host-drw/mac-alice");
    has(run(U, '(() => { POP = {k: "menu:host-more", id: "mac-alice"}; const s = hostDrawer("mac-alice"); POP = null; return s; })()'), 'data-wstart="mac-alice"', "普通用户在本人独立主机抽屉「更多 ▾」应看到启动 worker");
    const uPubDrw = drw(U, "#/host-drw/lab-fix-1");
    ok(!uPubDrw.includes('data-wstart="lab-fix-1"') && !run(U, '(() => { POP = {k: "menu:host-more", id: "lab-fix-1"}; const s = hostDrawer("lab-fix-1"); POP = null; return s; })()').includes('data-wstart="lab-fix-1"'), "普通用户在公共固定机抽屉绝不能看到启动 worker");
    ok(!uPubDrw.includes("bob") && !uPubDrw.includes("charlie"), "普通用户在公共固定机抽屉绝不能看到授权名单");
    // 彻底拦截 #/people 与 #/people/OWNER
    has(page(U, "#/people"), "组内人员与账号管理只有管理员看得到");
    page(U, "#/people/OWNER");
    ok(!run(U, "DKEY"), "普通用户访问 #/people/OWNER 不得打开人员抽屉");
    // #/me 收口（#756）：移除重复的「我的算力」表、外部主机卡片墙与 Colab 区块，保留页头紧凑摘要与命令行
    const uMeHtml = page(U, "#/me");
    clean(uMeHtml, "#448/#756 我的账号瘦身");
    ok(!uMeHtml.includes("我的外部主机") && !uMeHtml.includes("我的 Colab") && !uMeHtml.includes("<b>我的算力</b>"), "#/me 不应再重复渲染外部主机、Colab 或我的算力大表");
    has(uMeHtml, "命令行");
  });
}

function registerFleetGrab(ctx) {
  const {fs, path, ok, ta, clean, has, ovSrc, mkCtx, OVU, run, ADMIN_ME, el, drw, page, OWNER_ME, accCtx, J} = ctx;
  ta("overview", "SCM 强制刷新合并在途需求，离开后取消补读", async () => {
    const F = mkCtx(ovSrc, J("overview_grab.json"), {hash:"#/hosts/scm", filename:"overview.js", me:ADMIN_ME});
    let release, calls = 0;
    F.fetch = () => new Promise(resolve => {
      calls++;
      release = () => resolve({status:304});
    });
    for (const leave of [false, true]) {
      const n = calls;
      const first = run(F, "grabLoad(true)");
      await run(F, "grabLoad(true)");
      await run(F, "grabLoad(true)");
      ok(calls === n + 1, "强制刷新不得并发");
      if (leave) run(F, "grabLeave()");
      release();
      await first;
      ok(calls === n + (leave ? 1 : 2), "仅未离开时合并补读一次");
      release();
      await new Promise(resolve => setTimeout(resolve, 0));
      ok(!run(F, "GRAB.loading"), "补读结束释放锁");
    }
  });
  ta("overview", "抢卡响应体挂起时截止读取并恢复常规概览轮询", async () => {
    const F = mkCtx(ovSrc, J("overview_grab.json"), {hash:"#/hosts/scm", filename:"overview.js", me:ADMIN_ME});
    const timers = new Map();
    F.setTimeout = (fn, ms) => { timers.set(fn, ms); return fn; };
    F.clearTimeout = fn => timers.delete(fn);
    let polls = 0;
    for (const code of ["poll(undefined, true)", "grabLoad(true)", 'colabGrabLoad("colab:boss")']) {
      let signal;
      F.fetch = async (u, opts) => ({ok:true, status:200, json: () => new Promise((_, reject) => {
        signal = opts.signal;
        signal?.addEventListener("abort", () => reject(new Error("中止")));
      })});
      const pending = run(F, code);
      await new Promise(resolve => setTimeout(resolve, 0));
      const deadline = [...timers.keys()].find(fn => timers.get(fn) === 15000);
      ok(signal && deadline, "读取响应体时仍需保留截止计时：" + code);
      if (code.startsWith("poll")) ok(run(F, "grabPollPending"), "到期补读期间暂停常规轮询");
      deadline();
      await pending;
      ok(signal.aborted && !timers.has(deadline), "超时取消请求并清理计时器");
      ok(run(F, "!grabPollPending && !overviewReads && !GRAB.loading && !CGRAB?.loading"), "超时释放读取锁");
    }
    F.fetch = async u => { if (u === "overview.json") polls++; return {status:304}; };
    ctx.fire(F, "visibilitychange", F.document);
    ok(polls === 1, "超时后切回页面应恢复常规概览轮询");
  });
  ta("overview", "SCM 与 Colab 抢卡到期补读、退避和换轮", async () => {
    // 复用真实秒钟回调与条件请求，独立推进虚拟时间，不修改宿主 Date。
    let sec = 0, tick, response = null;
    const reads = [];
    const F = mkCtx(ovSrc, J("overview_grab.json"), {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME});
    F.Date = class extends Date { static now() { return (10000 + sec) * 1000; } };
    F.setInterval = fn => { tick = fn; return 1; };
    F.fetch = async u => {
      reads.push([u, sec]);
      return {ok: !!response, status: response ? 200 : 304, json: async () => response};
    };
    const cd = {};
    const query = F.document.querySelector;
    F.document.querySelector = sel => sel === "[data-grab-cd]" ? cd : query.call(F.document, sel);
    run(F, 'DKEY = "grab:"; grabApplyView({summary:{waiting:1}, server_time:10000, next_check_at:10001}); grabClockSync()');
    for (; sec <= 60; sec++) await tick();
    ok(JSON.stringify(reads.map(x => x[1])) === "[3,6,11,19,31,43]" && reads.every(x => x[0] === "fleet/grab.json"),
      "归零后只有限次退避补读本地抢卡状态：" + JSON.stringify(reads));
    run(F, 'grabLeave(); grabClockSync()');
    await tick();
    sec += 2;
    F.document.hidden = true;
    await tick();
    ok(reads.length === 6, "隐藏页不得补读");
    F.document.hidden = false;
    F.document.activeElement = {closest: () => ({type:"text"})};
    response = {summary:{waiting:1}, server_time:10063, next_check_at:10090};
    await tick();
    ok(run(F, "PENDING"), "编辑中只更新数据，延后重绘");
    F.document.activeElement = null;
    run(F, "PENDING = false");
    sec += 5;
    await tick();
    ok(reads.length === 7 && cd.textContent.includes("22 秒"), "重开后新一轮恢复倒计时并停拉");
    sec = 90;
    await tick();
    run(F, 'GRAB.data.summary.waiting = 0; grabClockSync()');
    sec += 3;
    await tick();
    ok(reads.length === 7 && run(F, "GRAB_CLOCK === null"), "无待抢立即停止秒钟并清除补读");
    run(F, 'grabLeave(); DKEY = null; location.hash = "#/colab"');
    const node = {getAttribute: k => k === "data-cgrab-cd" ? "0" : "首枪就绪", hasAttribute: k => k === "data-cgrab-wait"};
    F.document.querySelector = () => node;
    F.document.querySelectorAll = () => [node];
    response = null;
    run(F, "colabGrabClockSync()");
    for (; sec <= 99; sec++) await tick();
    ok(JSON.stringify(reads.slice(7)) === '[["overview.json",95],["overview.json",98]]', "首枪与普通倒计时共用退避，只补读概览：" + JSON.stringify(reads));
    node.getAttribute = k => k === "data-cgrab-cd" ? "10200" : "下次试抢";
    sec += 8;
    await tick();
    ok(reads.length === 9 && node.textContent.includes("下次试抢"), "下轮试抢恢复倒计时");
    run(F, "colabGrabClockStop()");
  });

  ta("overview", "目标池自动抢卡：工具栏入口、卡片标记、优先级 0、向导、善后确认与公网只读隔离（#1098）", async () => {
    // 0. 宽屏/窄屏向导下拉框与输入框占满列宽及窄屏节头防竖排样式契约
    const ovCss = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCss, ".grab-wiz .fld-in, .grab-wiz select.fld-in, .grab-wiz input.fld-in { width: 100%; min-width: 0; max-width: 100%; box-sizing: border-box;", "向导下拉框与输入框必须铺满列宽防 120px 折行");
    has(ovCss, "#fleet-grab-drawer .ao-sec-hd { flex-wrap: wrap; }", "抽屉节头必须允许换行防止窄屏右侧按钮挤扁标题");
    has(ovCss, "#fleet-grab-drawer .ao-sec-hd > b { white-space: nowrap; flex-shrink: 0; }", "抽屉节头标题必须 nowrap + flex-shrink:0 防止中文竖排折字");
    const SG = JSON.parse(JSON.stringify(J("overview_grab.json")));
    const calls = [];
    const gv = SG.fleet.ops.grab_view;
    const mkGrabFetch = () => async (url, opt = {}) => {
      const u = String(url).replace(/^\/+/, "");
      const body = opt.body ? JSON.parse(opt.body) : null;
      calls.push([u, opt.method || "GET", body]);
      if (u === "fleet/grab.json") return {ok: true, status: 200, headers: {get: () => null}, json: async () => gv};
      if (u === "fleet/grab/preview") {
        const tgts = Array.isArray(body?.targets) && body.targets.length ? body.targets : [{pool: body?.target_pool || "pool-private", spec: body?.target_spec || ""}];
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({
          ok: true, can_create: true, block_code: null, block_reason: null,
          template_source: "source_clone", template_ok: true,
          targets: tgts,
          target_checks: tgts.map((t, i) => ({
            tier: i + 1, pool: t.pool, spec: t.spec || "", resolved_spec: i === 0 ? null : "s3a",
            resolved_spec_name: i === 0 ? null : "bak-1GPU", template_ok: true,
            free_gpus: i === 0 ? 0 : 1, exhausted: i === 0,
            quota: {ok: true, note: "公用池当前 4 卡，同类别扣旧 1 卡，净增后 4 卡"},
            ok: i > 0, reasons: i === 0 ? ["当前满卡（空 0 卡）"] : [],
            reason_codes: i === 0 ? ["exhausted"] : [],
          })),
          quota: {ok: true, note: "公用池当前 4 卡，同类别扣旧 1 卡，净增后 4 卡"},
          risks: ["第 1 档 pool-private：当前满卡（空 0 卡）"],
        })};
      }
      if (u === "fleet/grab/create") {
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({
          task: {id: "g_new99", priority: body.priority, mode: body.mode, status: "waiting"},
          created: true, grab: gv,
        })};
      }
      if (u === "fleet/grab/settings") {
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({
          settings: {interval_s: body.interval_s, default_wait_h: body.default_wait_h}, grab: gv,
        })};
      }
      if (u === "fleet/grab/priority") {
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({updated: [{id: body.id, priority: body.priority}], grab: gv})};
      }
      if (u === "fleet/grab/edit") {
        if (body?.note === "trigger_409") {
          return {ok: false, status: 409, headers: {get: () => null}, json: async () => ({error: "任务状态已变化，请刷新后重试"})};
        }
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({
          task: {id: body.id, rev: (body.rev || 1) + 1, priority: body.priority, targets: body.targets},
          settings: {interval_s: body.interval_s ?? 60, default_wait_h: 48},
          rev: 16, settings_rev: (body.settings_rev ?? 2) + (body.interval_s != null ? 1 : 0),
          msg: `已保存任务 ${body.id} 配置`, grab: gv,
        })};
      }
      if (u === "fleet/grab/reconcile" || u === "fleet/grab/resolve") {
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({grab: gv, ops: SG.fleet.ops})};
      }
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({grab: gv})};
    };

    // 1. 内网管理员：工具栏按钮、红点计数、服务器卡片标记与满池快捷入口
    const A = mkCtx(ovSrc, SG, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkGrabFetch()});
    const scmHtml = page(A, "#/hosts/scm");
    clean(scmHtml, "#1098 平台服务器页");
    has(scmHtml, 'id="fleet-grab-btn"', "工具栏应渲染自动抢卡入口");
    has(scmHtml, '<span class="ct bad">3</span>', "存在待处理异常任务时工具栏应显示红点计数");
    has(scmHtml, "抢卡守候中 → pool-private 等2池", "多档守候任务在主机卡应显示紧凑「等2池」标签");
    has(scmHtml, "#1 pool-private → #2 pool-backup", "多档主机卡 tooltip 应列出完整目标池优先级顺序");
    has(scmHtml, '<span class="grab-chip-txt">抢卡守候中 → pool-a100-80g-sxm4-cluster-highmem-tier1 等2池</span>', "超长目标池名抢卡胶囊应使用内部 .grab-chip-txt 保证按钮尾部省略号生效");
    has(scmHtml, "#1 pool-a100-80g-sxm4-cluster-highmem-tier1 → #2 pool-backup", "超长目标池名胶囊悬停提示应保留完整多档路线");
    has(scmHtml, '<span class="fc-ad" data-tip="198.51.100.223:15152">198.51.100.223:15152</span>', "卡片副标地址应保留完整 IP:端口悬停提示且不做左端截断");
    has(scmHtml, "nodeC-A100-80G-SXM4-1GPU 1/8", "多规格池标题应完整输出长规格余量供自然折行");
    has(scmHtml, "nodeD-H800-80G-NVLink-1GPU 0/8", "多规格池标题尾部规格不得被省略或丢失");
    has(scmHtml, "阶梯升级中 → pool-private", "由次优档自动续挂的服务器卡片应显示「阶梯升级中」标签");
    has(scmHtml, "抢卡待善后", "srv-h 卡片应展示待善后标签");
    has(scmHtml, 'data-drw="#/hosts/scm/grab/pool%3Apool-public"', "目标池满卡时仍应渲染挂自动抢卡快捷入口");

    // 2. 服务器详情抽屉「更多 ▾」：已有任务显示「查看抢卡任务」，借用中禁用并给清晰原因，合格源机给「挂自动抢卡」
    drw(A, "#/hosts/scm/srv/srv-d");
    const dWait = run(A, '(() => { POP = {k: "menu:srv-more", id: "srv-d"}; const s = srvDrawer("srv-d"); POP = null; return s; })()');
    has(dWait, "查看抢卡任务"); has(dWait, "查看任务 g_wait0");
    drw(A, "#/hosts/scm/srv/srv-b");
    const borItem = run(A, 'grabSrvMenuItem(srvById("srv-b"))');
    ok(borItem?.disabled === true && String(borItem?.tip || "").includes("借用中暂不支持跨池自动抢卡"), "借用中源机应禁用并说明原因");
    ok(!run(A, 'srvDrawer("srv-b")').includes('data-popmenu="srv-more"'), "借用中且无其他可执行菜单项时不应渲染空壳更多菜单");
    drw(A, "#/hosts/scm/srv/srv-g");
    const dElig = run(A, '(() => { POP = {k: "menu:srv-more", id: "srv-g"}; const s = srvDrawer("srv-g"); POP = null; return s; })()');
    has(dElig, 'data-drw="#/hosts/scm/grab/srv%3Asrv-g"', "合格源机详情抽屉「更多 ▾」应给挂自动抢卡快捷入口");

    // 3. 自动抢卡管理抽屉：12 态标签、优先级 0（严禁被 || 50 吞掉）、default_wait_h=null 无限守候、待善后双机并存、熔断恢复、历史折叠与 DSTACK 返回
    ok(run(A, "grabPrio({priority: 0}) === 0 && grabPrio({priority: '0'}) === 0 && grabPrio({}) === 50"), "grabPrio 必须严格保留优先级 0");
    ok(run(A, "(() => { const s0 = D.fleet.ops.grab_view.settings.default_wait_h; D.fleet.ops.grab_view.settings.default_wait_h = null; const v = grabCurSettings().default_wait_h; D.fleet.ops.grab_view.settings.default_wait_h = s0; return v === 0; })()"), "default_wait_h=null 必须映射为 0（无限）而非回退 48");
    const gDrw = drw(A, "#/hosts/scm/grab");
    clean(gDrw, "#1098 自动抢卡抽屉");
    has(gDrw, 'class="grab-status-bar"', "抽屉顶部应渲染 1 行紧凑状态条");
    has(gDrw, "检查间隔：1 分钟 · 点击调整自动检查", "检查参数表单应默认收进清晰提示点击调整自动检查的折叠摘要栏");
    has(gDrw, 'data-ax="fleet-grab"', "SCM 巡检设置应复用全站共用单端点时间轴");
    has(gDrw, "最低 15 秒（再低可能触发平台限流）", "SCM 巡检设置应提示最低 15 秒防限流");
    ok(!gDrw.includes("最短间隔") && !gDrw.includes("最长间隔"), "SCM 巡检设置不得再出现旧双输入框");
    ok(!/<details[^>]*data-grabcfgfold[^>]*\bopen\b/.test(gDrw), "巡检节奏设置折叠区默认必须处于关闭状态");
    has(gDrw, 'data-grab="edit-open"', "静止态任务卡片应渲染统一的「编辑」按钮");
    ok(!gDrw.includes("调优先级"), "卡片按钮组应升级为统一「编辑」，不再渲染孤立的「调优先级」按钮");
    has(gDrw, "P0", "优先级 0 任务必须展示为 P0 而非 P50");
    has(gDrw, "pool-backup", "守候队列应展示多档位备选池");
    has(gDrw, "第1档 pool-private 满卡；第2档 pool-backup 配额满", "守候队列应展示逐档紧凑未命中原因");
    has(gDrw, "守候中"); has(gDrw, "待善后（双机并存）"); has(gDrw, "出错已暂停"); has(gDrw, "待核对");
    has(gDrw, "双机并存待善后"); has(gDrw, "核对恢复"); has(gDrw, "复核后重试停止旧机"); has(gDrw, "确认已手工善后并关闭");
    has(gDrw, "恢复守候"); has(gDrw, "最近已完成 / 取消 / 到期记录（1 条）");
    has(gDrw, "阶梯升级中", "由次优档自动续挂的队列任务应显示「阶梯升级中」徽标");
    has(gDrw, "已自动续挂更高档位", "命中次优档的历史完成记录应展示已自动续挂更高档位及承接任务编号");
    has(gDrw, "命中 #2", "多档历史完成记录应明确标注实际命中档位 #2");

    // 4. 善后二次确认弹窗（popConfirm）并提交 POST /fleet/grab/resolve
    run(A, 'grabAct("resolve-pop", {id: "g_clean1", action: "retry_stop_old", rev: "5"})');
    const popHtml = el(A, "drwp").innerHTML;
    has(popHtml, "再次核对旧作业身份、运行状态与强停授权", "重试停旧应弹二次确认并说明重新做安全复核");
    await run(A, 'grabAct("resolve", {id: "g_clean1", action: "retry_stop_old", rev: "5"})');
    ok(calls.some(([u, m, b]) => u === "fleet/grab/resolve" && m === "POST" && b?.id === "g_clean1" && b?.action === "retry_stop_old"), "应调用 POST /fleet/grab/resolve");

    // 5. 创建向导（多档位添加/调序/删档、GPU 胶囊与输入同容器、高级选项默认折叠+动态摘要、逐档预检、优先级 0 + 幂等 request_id）
    const wDrw = drw(A, "#/hosts/scm/grab/srv%3Asrv-g");
    clean(wDrw, "#1108 跨池迁移创建向导");
    has(wDrw, "允许强停这台机上正在跑的实验（已沟通 / 自用）");
    has(wDrw, "高级选项（自动选规格 · 守候 48h · P50）", "低频高级选项默认折叠且回显当前摘要");
    ok(!/<details[^>]*data-gwadv[^>]*\bopen\b/.test(wDrw), "高级选项折叠区默认必须处于关闭状态");
    ok(run(A, "GWIZ.force_ack === false"), "强停授权勾选框默认必须关闭");
    run(A, 'grabAct("wiz-mode", {mode: "open"})');
    const openWizHtml = el(A, "drwp").innerHTML;
    ok(/class="grab-gpu-fld"[\s\S]*id="gw-gpus"[\s\S]*data-grab="wiz-gpu"/.test(openWizHtml), "GPU 卡数快捷胶囊必须与输入框绑在同一个 .grab-gpu-fld 容器内");
    run(A, 'grabAct("wiz-mode", {mode: "migrate"})');
    ok(run(A, 'GWIZ.mode === "migrate" && GWIZ.sid === "srv-g"'), "跨池迁移 → 空位补开 → 跨池迁移切换必须保留已选源机 srv-g");
    // 添加备选池并调序（srv-g 在 pool-private，只能选 pool-public 与 pool-backup）
    run(A, 'grabAct("wiz-tier-add")');
    await new Promise(r => setTimeout(r, 0));
    const multiHtml = el(A, "drwp").innerHTML;
    has(multiHtml, "#1 优先", "多于 1 档时应显示 #1 优先序号");
    has(multiHtml, "#2 备选", "多于 1 档时应显示 #2 备选序号");
    has(multiHtml, "抢到次优档后自动继续等更优档", "多于 1 档时应显示默认开启的阶梯升级勾选");
    ok(run(A, "GWIZ.continue_upgrade === true"), "多档位默认应开启 continue_upgrade");
    has(multiHtml, "满卡（守候）", "逐档预检应简洁展示第 1 档满卡守候");
    has(multiHtml, "可直接开", "逐档预检应简洁展示第 2 档有空可直接开");
    ok(run(A, 'GWIZ.targets.length === 2 && GWIZ.targets.every(t => t.pool !== "pool-private")'), "备选池必须自动过滤迁移源机所在池且不重复");
    const firstBefore = run(A, "GWIZ.targets[0].pool");
    run(A, 'grabAct("wiz-tier-up", {idx: "1"})');
    ok(run(A, `GWIZ.targets[1].pool === ${JSON.stringify(firstBefore)}`), "点击 ↑ 应上移备选池优先级");
    run(A, 'GWIZ.priority = 0; render(false)');
    const p0Html = el(A, "drwp").innerHTML;
    has(p0Html, 'value="0"', "优先级输入框应保留 0");
    has(p0Html, "高级选项（自动选规格 · 守候 48h · P0）", "改优先级后高级选项折叠摘要应动态回显 P0");
    await run(A, 'grabAct("wiz-submit")');
    const crCall = calls.find(([u]) => u === "fleet/grab/create");
    ok(!!crCall && crCall[2].priority === 0 && crCall[2].continue_upgrade === true && crCall[2].mode === "migrate" && crCall[2].sid === "srv-g" && Array.isArray(crCall[2].targets) && crCall[2].targets.length === 2 && /^req_/.test(crCall[2].request_id), "创建请求应携带 targets 数组、continue_upgrade=true、严格保留 priority=0 与幂等 request_id");

    // 5b. 离线预览态（!LIVE 或静态预览服务返回 HTTP 501）跳过实时预检，不报红字 HTTP 501
    const PV501 = mkCtx(ovSrc, SG, {hash: "#/hosts/scm/grab/srv%3Asrv-g", filename: "overview.js", me: ADMIN_ME, fetch: async (u) => {
      if (String(u).includes("fleet/grab.json")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => gv};
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({})};
    }});
    drw(PV501, "#/hosts/scm/grab/srv%3Asrv-g");
    await new Promise(r => setTimeout(r, 0));
    const pv501Html = el(PV501, "drwp").innerHTML;
    has(pv501Html, "离线预览模式跳过实时预检", "静态预览 HTTP 501 应显示温和离线预览提示");
    ok(!pv501Html.includes("HTTP 501"), "静态预览不得弹出红字 HTTP 501");

    // 5c. 审查回归（P1 + 2 P2）：
    // (1) P1：对源机 A 勾选 force_ack 后更换源机 B 或切换模式，必须立刻重置 force_ack=false 且不带旧确认
    run(A, 'grabAct("wiz-open", {mode: "migrate", sid: "srv-g"})');
    run(A, 'grabInput({dataset: {gw: "force_ack"}, checked: true}, "change")');
    ok(run(A, "GWIZ.force_ack === true"), "勾选后 force_ack 应为 true");
    const pvCallsBefore = calls.length;
    run(A, 'grabInput({dataset: {gw: "sid"}, value: "srv-a"}, "change")');
    ok(run(A, 'GWIZ.sid === "srv-a" && GWIZ.force_ack === false'), "切换源服务器必须立即将 force_ack 重置为 false");
    const lastPv = calls.slice(pvCallsBefore).find(([u]) => u === "fleet/grab/preview");
    ok(!lastPv || lastPv[2]?.force_ack === false, "切换源服务器后的预览请求严禁携带 force_ack: true");
    run(A, 'grabInput({dataset: {gw: "force_ack"}, checked: true}, "change"); grabAct("wiz-mode", {mode: "open"}); grabAct("wiz-mode", {mode: "migrate"});');
    ok(run(A, "GWIZ.force_ack === false"), "模式往返切换后 force_ack 必须保持 false");

    // (2) P2：grabLoad 首次返回 HTTP 500 时记录退避时间，多次 render() 绝不零延时死循环重试；手动点击刷新仍可立即重试
    let errFetchN = 0;
    const S500 = JSON.parse(JSON.stringify(SG));
    delete S500.fleet.ops.grab_view;
    const E500 = mkCtx(ovSrc, S500, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: async (u) => {
      if (String(u).includes("fleet/grab.json")) {
        errFetchN++;
        return {ok: false, status: 500, headers: {get: () => null}, json: async () => ({error: "boom"})};
      }
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({})};
    }});
    const e500Timers = [];
    E500.setTimeout = fn => { e500Timers.push(fn); return e500Timers.length; };
    drw(E500, "#/hosts/scm/grab");
    for (let step = 0; step < 10 && e500Timers.length; step++) await e500Timers.shift()();
    run(E500, "render(false); render(false); grabPollIfDue();");
    for (let step = 0; step < 10 && e500Timers.length; step++) await e500Timers.shift()();
    ok(errFetchN === 1, "grabLoad 首次 500 失败后多次 render/poll 不得零延时死循环重试，实际请求次数=" + errFetchN);
    ok(run(E500, "GRAB.at > 0 && GRAB.retryAfter > Date.now()"), "失败后应记录 GRAB.at 与退避截止 GRAB.retryAfter");
    await run(E500, 'grabAct("refresh")');
    ok(errFetchN === 2, "人工点击刷新按钮必须允许立即重试，实际请求次数=" + errFetchN);

    // 回归（#1983）：#/colab 点击「立即采集」回调经 poll() -> grabPollIfDue() -> onFleetPage() 不得报错
    {
      const OCN = mkCtx(ovSrc, SG, {hash: "#/colab", filename: "overview.js", me: ADMIN_ME, fetch: async (u) => {
        const s = String(u);
        if (s.includes("collect?async=1")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({state: "done"})};
        if (s.includes("overview.json")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({...SG, generated: SG.generated + 1})};
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({})};
      }});
      await run(OCN, "collectNow()");
      ok(run(OCN, "OFFLINE") === null, "#/colab 点击立即采集回调经 poll() -> grabPollIfDue() -> onFleetPage() 不得报错");
    }

    // (3) P2：快捷进入向导时尚未加载 GRAB.data，异步 grabLoad 返回真实 default_wait_h（null 无限 / 72h）自动同步且不覆盖用户手改值
    const SSync = JSON.parse(JSON.stringify(SG));
    delete SSync.fleet.ops.grab_view;
    let respSettings = {interval_s: 60, default_wait_h: null};
    const SyncCtx = mkCtx(ovSrc, SSync, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: async (u) => {
      if (String(u).includes("fleet/grab.json")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({...gv, settings: respSettings})};
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({})};
    }});
    const syncTimers = [];
    SyncCtx.setTimeout = fn => { syncTimers.push(fn); return syncTimers.length; };
    drw(SyncCtx, "#/hosts/scm/grab/srv%3Asrv-g");
    ok(run(SyncCtx, "GWIZ.infinite === false && Number(GWIZ.wait_h) === 48 && !GWIZ.waitTouched"), "异步数据未到达前向导先以缺省 48 小时打开");
    for (let step = 0; step < 10 && syncTimers.length; step++) await syncTimers.shift()();
    ok(run(SyncCtx, "GWIZ.infinite === true && !GWIZ.waitTouched"), "异步返回 default_wait_h=null 时未手改向导应同步为无限守候");
    respSettings = {interval_s: 60, default_wait_h: 72};
    await run(SyncCtx, "grabLoad(true)");
    ok(run(SyncCtx, "GWIZ.infinite === false && Number(GWIZ.wait_h) === 72"), "异步返回 default_wait_h=72 时未手改向导应同步为 72 小时");
    run(SyncCtx, 'grabAct("wiz-wait", {val: "24"})');
    respSettings = {interval_s: 60, default_wait_h: 168};
    await run(SyncCtx, "grabLoad(true)");
    ok(run(SyncCtx, "GWIZ.waitTouched === true && Number(GWIZ.wait_h) === 24"), "用户手工修改守候时长后异步加载绝不得覆盖");

    // (4) 红队回归：未知余量显示「余量待查（创建后巡检核对）」不误标「可直接开」；空池过滤与异步回填不造空第 1 档
    const unkHtml = run(A, `grabPreviewHtml({pv: {
      ok: false, can_create: true, block_reason: null, template_ok: true,
      target_checks: [{tier: 1, pool: "pool-public", spec: "", resolved_spec: null, template_ok: true,
        free_gpus: null, unknown_free: true, exhausted: false, quota: {ok: true, note: "公用池当前 2 卡"},
        ok: false, reasons: ["余量待查（创建后巡检核对）"]}],
      quota: {ok: true, note: "公用池当前 2 卡"}, risks: [],
    }})`);
    has(unkHtml, "余量待查（创建后巡检核对）", "未知余量预检应明确提示余量待查");
    ok(!unkHtml.includes("可直接开"), "未知余量绝不可误标可直接开");
    const SBlank = JSON.parse(JSON.stringify(SG));
    SBlank.fleet.ops.pools = {"": {id: "", specs: []}, "   ": {id: "", specs: []}};
    SBlank.fleet.servers.forEach(x => { x.pool = ""; });
    SBlank.fleet.mine.forEach(x => { x.pool = ""; });
    delete SBlank.fleet.ops.grab_view;
    const BlankCtx = mkCtx(ovSrc, SBlank, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: async (u) => {
      if (String(u).includes("fleet/grab.json")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => gv};
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({})};
    }});
    const bTimers = [];
    BlankCtx.setTimeout = fn => { bTimers.push(fn); return bTimers.length; };
    drw(BlankCtx, "#/hosts/scm/grab/new");
    ok(run(BlankCtx, "grabKnownPools().every(([p]) => p.trim().length > 0)"), "grabKnownPools 必须过滤空池名");
    ok(run(BlankCtx, 'GWIZ.targets.length === 1 && GWIZ.targets[0].pool === ""'), "初始无池时向导保留待填第 1 档");
    for (let step = 0; step < 10 && bTimers.length; step++) await bTimers.shift()();
    ok(run(BlankCtx, 'GWIZ.targets.length === 1 && GWIZ.targets[0].pool !== ""'), "grabApplyView 异步回包后应自动回填空档位");
    run(BlankCtx, 'GWIZ.targets = [{pool: "", spec: ""}]; grabAct("wiz-tier-add");');
    ok(run(BlankCtx, 'GWIZ.targets.length === 1 && GWIZ.targets[0].pool !== ""'), "点击 + 添加备选池遇空档应优先补齐而非造空第 1 档");

    // 5d. #1138：静止态任务一站式「编辑」表单（多档位增删调序/规格/优先级/守候时长/强停/续挂/轮询间隔）、轮询防反弹草稿保持与提交
    drw(A, "#/hosts/scm/grab");
    run(A, 'grabAct("edit-open", {id: "g_wait0"})');
    const edHtml = el(A, "drwp").innerHTML;
    clean(edHtml, "#1138 任务卡片编辑展开态");
    has(edHtml, 'data-grab-edit="g_wait0"', "点击编辑应在当前卡片展开紧凑编辑表单");
    has(edHtml, 'data-ge="tier_pool"', "编辑表单应含目标池档位下拉");
    has(edHtml, 'data-ge="tier_spec"', "编辑表单应含单档规格下拉");
    has(edHtml, 'data-ge="priority"', "编辑表单应含优先级输入框");
    has(edHtml, 'data-ge="max_wait_h"', "编辑表单应含守候时长输入框");
    has(edHtml, 'data-ge="infinite"', "编辑表单应含无限守候开关");
    has(edHtml, 'data-geadv', "次级配置应收进可折叠 dfold 容器");
    ok(!/<details[^>]*data-geadv[^>]*\bopen\b/.test(edHtml), "次级配置折叠区默认必须处于关闭状态");
    has(edHtml, "更多设置（巡检 1 分钟 · 不强停在跑实验 · 命中次优后继续）", "次级配置折叠摘要必须清晰回显当前巡检与策略摘要");
    has(edHtml, 'data-ge="force_stop"', "跨池迁移任务编辑表单应展示强停开关");
    has(edHtml, 'data-ge="continue_upgrade"', "多档任务编辑表单应展示命中次优档继续守候更优档开关");
    has(edHtml, 'data-ax="fleet-grab-edit"', "编辑表单应复用共用单端点时间轴");
    has(edHtml, 'data-ge="interval_s"', "编辑表单应含单一固定巡检间隔秒数输入");
    has(edHtml, "全队列共享单次查询，最低 15 秒", "轮询间隔快捷区应标明全队列共享与限流提示");
    // 巡检间隔校验出错（14s）自动展开折叠区，且 15s 轮询后仍保持展开态防反弹
    run(A, 'GRAB.edit.advOpen = false; grabInput({dataset: {ge: "interval_s"}, value: "14"}, "input"); render(false);');
    ok(/<details[^>]*data-geadv[^>]*\bopen\b/.test(el(A, "drwp").innerHTML), "巡检间隔校验出错时次级配置折叠区须自动展开");
    run(A, 'grabInput({dataset: {ge: "interval_s"}, value: "120"}, "input");');
    // 修改草稿 + 15s/30s 轮询 grabApplyView 防反弹校验（含 advOpen 展开态保持与摘要更新）
    run(A, 'grabAct("edit-tier-up", {idx: "1"}); grabInput({dataset: {ge: "priority"}, value: "12"}, "input"); grabInput({dataset: {ge: "force_stop"}, checked: true}, "change"); grabInput({dataset: {ge: "note"}, value: "草稿不丢"}, "input"); grabAct("edit-wait", {val: "72"});');
    run(A, 'grabApplyView(JSON.parse(JSON.stringify(D.fleet.ops.grab_view))); render(false);');
    const edAfterPoll = el(A, "drwp").innerHTML;
    ok(run(A, 'GRAB.edit?.id === "g_wait0" && GRAB.edit.advOpen === true && GRAB.edit.priority === "12" && GRAB.edit.force_stop === true && GRAB.edit.note === "草稿不丢" && GRAB.edit.interval_s === "120" && GRAB.edit.wait_h === "72" && GRAB.edit.targets[0].pool === "pool-backup"'), "轮询刷新 grabApplyView + render 不得覆盖草稿或合上已展开的折叠区");
    ok(/<details[^>]*data-geadv[^>]*\bopen\b/.test(edAfterPoll), "15s 轮询重绘后已展开的次级折叠区必须保持展开");
    has(edAfterPoll, "更多设置（巡检 2 分钟 · 允许强停 · 命中次优后继续 · 备注：草稿不丢）", "折叠摘要应动态回显最新修改后的配置");
    // 本地校验拦截非法 < 15 秒
    run(A, 'grabInput({dataset: {ge: "interval_s"}, value: "14"}, "input")');
    ok(run(A, 'grabEditValidate().includes("15–3600")'), "小于 15 秒巡检间隔须在提交前被实时校验拦截");
    run(A, 'grabInput({dataset: {ge: "interval_s"}, value: "120"}, "input")');
    await run(A, 'grabAct("edit-save")');
    const edCall = calls.find(([u]) => u === "fleet/grab/edit");
    ok(!!edCall && edCall[2].id === "g_wait0" && edCall[2].priority === 12 && edCall[2].force_stop === true && edCall[2].max_wait_h === 72 && edCall[2].interval_s === 120 && edCall[2].settings_rev === 2 && edCall[2].note === "草稿不丢" && edCall[2].targets[0].pool === "pool-backup", "保存修改应携带完整变更与 interval_s / settings_rev 提交 POST /fleet/grab/edit");
    // 顶部设置区：时间轴/输入框调 15 秒保存通过，14 秒拦截
    run(A, 'grabApplyCfgAxis(15);');
    await run(A, 'grabAct("cfg-save")');
    const cfg15Call = calls.filter(([u]) => u === "fleet/grab/settings").at(-1);
    ok(!!cfg15Call && cfg15Call[2]?.interval_s === 15, "SCM 顶部设置区应允许保存 15 秒固定间隔：" + JSON.stringify(cfg15Call));
    run(A, 'grabInput({dataset: {grabCfg: "interval_s"}, value: "14"}, "input");');
    ok(run(A, 'grabCheckCfg().body === null && grabCheckCfg().errs.length > 0'), "SCM 顶部设置区输入 14 秒应拦截");
    run(A, 'grabAct("cfg-reset");');
    ok(run(A, "GRAB.edit === null"), "保存成功后应自动收起编辑表单");
    // tripped open 任务也可编辑，且不显示跨池强停开关；统一优先级范围 0–9999（向导与编辑同源）
    run(A, 'grabAct("edit-open", {id: "g_trip2"})');
    const edTripHtml = el(A, "drwp").innerHTML;
    has(edTripHtml, 'data-grab-edit="g_trip2"', "已熔断任务应支持展开编辑表单");
    ok(!edTripHtml.includes('data-ge="force_stop"'), "空位补开任务编辑表单不得显示跨池强停开关");
    ok(run(A, 'grabCheckPriority("9999").err === "" && grabCheckPriority("10000").err !== ""'), "前后端优先级范围须统一为 0–9999");

    // 5e. 红队回归（P2-3/P2-4/P2-5）：提交中禁止切换、409 冲突保留草稿并给重新载入按钮、快照缺失池/规格保留原值提示
    run(A, 'GRAB.edit.busy = true; grabAct("edit-open", {id: "g_wait0"});');
    ok(run(A, 'GRAB.edit?.id === "g_trip2"'), "保存提交期间禁止跨卡片切换编辑目标");
    run(A, 'GRAB.edit.busy = false; GRAB.edit.targets = [{pool: "pool-ghost", spec: "spec-ghost"}]; render(false);');
    const missHtml = el(A, "drwp").innerHTML;
    has(missHtml, "pool-ghost（当前列表未确认）", "列表缺失的原目标池须显式保留并标注未确认");
    has(missHtml, "spec-ghost（当前列表未确认）", "列表缺失的原规格须显式保留并标注未确认");
    // 409 冲突恢复 + 重新载入最新配置
    run(A, 'GRAB.edit.note = "trigger_409"; GRAB.edit.targets = [{pool: "pool-private", spec: ""}];');
    await run(A, 'grabAct("edit-save")');
    const confHtml = el(A, "drwp").innerHTML;
    ok(run(A, 'GRAB.edit?.conflict === true && GRAB.edit.busy === false'), "收到 409 冲突须保留草稿并标记 conflict");
    has(confHtml, 'data-grab="edit-reload"', "409 冲突时须提供「重新载入最新配置」按钮");
    run(A, 'grabAct("edit-reload");');
    ok(run(A, 'GRAB.edit?.id === "g_trip2" && GRAB.edit.conflict === false && GRAB.edit.note === ""'), "点击重新载入最新配置应重置草稿并清除冲突标记");
    // 轮询回包任务已取消/离开静止态时及时收敛退出编辑
    run(A, 'const snap2 = JSON.parse(JSON.stringify(D.fleet.ops.grab_view)); snap2.tasks = snap2.tasks.filter(x => x.id !== "g_trip2"); grabApplyView(snap2);');
    ok(run(A, "GRAB.edit === null"), "轮询发现编辑中任务已取消或离开静止态时应自动退出编辑");

    // 5f. Codex P2 回归（同模式全清）：焦点停留在原生 <select>（selecting() === true）时切换目标池，编辑表单与创建向导关联规格下拉须立刻切换为新池规格
    drw(A, "#/hosts/scm/grab");
    run(A, 'grabAct("edit-open", {id: "g_wait0"})');
    run(A, 'document.activeElement = {type: "select-one", closest(q) { return /select/.test(q) ? this : null; }}; PENDING = false;');
    ok(run(A, "selecting() === true"), "测试前置：焦点在原生 <select> 上时 selecting() 必须为 true");
    run(A, 'grabInput({dataset: {ge: "tier_pool", idx: "0"}, value: "pool-a100-80g-sxm4-cluster-highmem-tier1"}, "change")');
    const edSelHtml = el(A, "drwp").innerHTML;
    const edSpec0 = (edSelHtml.match(/<select id="ge-spec-0"[\s\S]*?<\/select>/) || [""])[0];
    ok(edSpec0.includes("s4a") && !edSpec0.includes('value="s1"'), "编辑表单焦点在目标池 <select> 上切换新池后，关联规格下拉 #ge-spec-0 须立即更新为新池规格");
    ok(run(A, 'PENDING === false && GRAB.edit.targets[0].spec === ""'), "编辑表单切换目标池不得被 selecting() 延迟拦截且须清空旧规格");
    run(A, 'grabAct("edit-cancel")');
    // 创建向导同模式回归：焦点在目标池 <select> 上切换新池，高级选项内关联规格 #gw-spec-0 须立刻更新
    run(A, 'grabAct("wiz-cancel"); grabAct("wiz-open", {mode: "open", pool: "pool-private"});');
    run(A, 'document.activeElement = {type: "select-one", closest(q) { return /select/.test(q) ? this : null; }}; PENDING = false;');
    run(A, 'grabInput({dataset: {gw: "tier_pool", idx: "0"}, value: "pool-backup"}, "change")');
    const wizSelHtml = el(A, "drwp").innerHTML;
    const wizSpec0 = (wizSelHtml.match(/<select id="gw-spec-0"[\s\S]*?<\/select>/) || [""])[0];
    ok(wizSpec0.includes("s3a") && !wizSpec0.includes('value="s1"'), "创建向导焦点在目标池 <select> 上切换新池后，关联规格下拉 #gw-spec-0 须立即更新为新池规格");
    ok(run(A, 'PENDING === false && GWIZ.targets[0].spec === ""'), "创建向导切换目标池不得被 selecting() 延迟拦截且须清空旧规格");
    run(A, 'document.activeElement = document.body; grabAct("wiz-cancel");');

    // 6. 公网管理员无 public_ops：只读查看抽屉，绝不渲染任何写按钮
    const pubMe = {...ADMIN_ME, entry: "public", ops: false};
    const P = mkCtx(ovSrc, SG, {hash: "#/hosts/scm", filename: "overview.js", me: pubMe, fetch: mkGrabFetch()});
    const pubScm = page(P, "#/hosts/scm");
    has(pubScm, 'id="fleet-grab-btn"', "公网管理员仍可打开自动抢卡抽屉只读查看");
    ok(!pubScm.includes("pg-grab-btn"), "公网无 public_ops 绝不渲染池分组挂自动抢卡写按钮");
    const pubDrw = drw(P, "#/hosts/scm/grab");
    clean(pubDrw, "#1098 公网只读自动抢卡抽屉");
    has(pubDrw, "双机并存待善后");
    ok(!/data-grab="(?:wiz-open|cfg-save|edit-open|edit-save|pause|resume|cancel-pop|reconcile|resolve-pop|pause-all|resume-all)"/.test(pubDrw), "公网无 public_ops 抽屉内绝不渲染任何写操作按钮");

    // 7. 普通用户视角：完全隐藏工具栏按钮且无法打开自动抢卡抽屉
    const U = accCtx(OVU, OWNER_ME, "#/hosts/scm");
    const uScm = page(U, "#/hosts/scm");
    ok(!uScm.includes("fleet-grab-btn") && !uScm.includes("自动抢卡"), "普通用户不得看到自动抢卡入口");
    page(U, "#/hosts/scm/grab");
    ok(!run(U, "DKEY"), "普通用户直访 #/hosts/scm/grab 不得打开抽屉");
  });
}

function registerGuiSimplificationA(ctx) {
  const {fs, path, ok, t, ta, clean, has, tips, text, ovSrc, mkCtx, OV, RR, run, fire, ADMIN_ME, OWNER_ME, el, drw, page, accCtx} = ctx;

  ta("overview", "#1109 批 A：popMenu 底座、#/hosts/scm 单排工具栏、抽屉收敛、卡片减噪与自动运维折叠", async () => {
    // 0. CSS 底座契约：.pop 桌面高度上限、显式 .pop-md/.pop-lg、.pop-menu 与 .form-grid
    const ovCss = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    has(ovCss, "max-height: min(76vh, 620px); overflow-y: auto; overscroll-behavior: contain;", ".pop 应统一桌面端最大高度与内部滚动");
    ok(/\.pop\.pop-md\b[^{]*\{\s*width:\s*min\(480px/.test(ovCss), "应提供显式 .pop-md 宽度类");
    ok(/\.pop\.pop-lg\b[^{]*\{\s*width:\s*min\(560px/.test(ovCss), "应提供显式 .pop-lg 宽度类");
    has(ovCss, ".pop.pop-menu {", "应提供 .pop.pop-menu 菜单样式底座");
    has(ovCss, ".form-grid {", "应提供 .form-grid 统一表单网格底座");

    // 1. popMenu 公共组件：空菜单不渲染、分组与分隔线去重、勾选态、异常点透传（bad>warn>ok）、触发开关与 Esc 关闭、subPops 原地切换危险项确认
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    ok(run(C, 'popMenu("empty", "1", {label: "更多"}, [null, {sep: true}, {group: "空组"}]) === ""'), "无可用动作项且无 subPop 打开时不得渲染空按钮");
    const closedMenu = run(C, `popMenu("demo", "x", {id: "pm-demo", label: "更多"}, [
      {sep: true},
      {group: "空分组"},
      {group: "操作"},
      {label: "普通项", attrs: 'data-fop="sync"', dot: "var(--ok)"},
      {label: "勾选项", checked: true, dot: "var(--warn)"},
      {sep: true},
      {sep: true},
      {label: "危险项", danger: true, dot: "var(--bad)", sub: "需要二次确认"},
      {sep: true},
    ])`);
    has(closedMenu, 'id="pm-demo"');
    has(closedMenu, 'aria-haspopup="menu" aria-expanded="false"');
    has(closedMenu, 'style="background:var(--bad)"', "子项有 bad/warn/ok 时触发按钮应透传最高紧急度 bad 红点");
    ok(!closedMenu.includes('role="menu"'), "未打开时不渲染菜单列表");
    const openMenu = run(C, `(() => {
      POP = {k: "menu:demo", id: "x"};
      const s = popMenu("demo", "x", {id: "pm-demo", label: "更多"}, [
        {sep: true},
        {group: "空分组"},
        {group: "操作"},
        {label: "普通项", attrs: 'data-fop="sync"'},
        {label: "勾选项", checked: true},
        {sep: true},
        {sep: true},
        {label: "危险项", danger: true, sub: "需要二次确认"},
        {sep: true},
      ]);
      POP = null;
      return s;
    })()`);
    has(openMenu, 'class="pop pop-menu" role="menu"');
    has(openMenu, '<div class="pm-grp">操作</div>');
    ok(!openMenu.includes("空分组"), "空分组标题不应渲染");
    ok((openMenu.match(/class="pm-sep"/g) || []).length === 1, "连续与首尾分隔线应去重为 1 条");
    has(openMenu, 'class="pm-item on"');
    has(openMenu, ">✓</span>");
    has(openMenu, 'class="pm-item danger"');
    has(openMenu, '<span class="pm-sub">需要二次确认</span>');
    // Esc 关闭 popMenu
    run(C, 'POP = {k: "menu:scm-more", id: "", trigger: "fleet-more"}; render(false)');
    ok(run(C, 'popIs("menu:scm-more", "")'), "scm-more 菜单应处于打开态");
    fire(C, "keydown", {}, {key: "Escape"});
    ok(run(C, "POP === null"), "按 Escape 应关闭 popMenu");

    // 2. #/hosts/scm 单排工具栏（仅 3 一级位）、无池头重复抢卡按钮、满卡池尾切换为抢卡卡片、摘要 4 项、未登记短文案
    const scm = page(C, "#/hosts/scm");
    clean(scm, "#1109 scm");
    const fhdHead = scm.slice(scm.indexOf("<b>平台服务器</b>"), scm.indexOf('<div class="pg"', scm.indexOf("<b>平台服务器</b>")));
    ok(!fhdHead.includes("点卡片看详情"), "平台服务器页卡片头不应再保留常驻长副标题");
    ok(!fhdHead.includes('class="lnk" data-fop="reconnect"') && !fhdHead.includes('class="lnk" data-fop="logout"'), "一级栏不再平铺重连/退出行内链接");
    has(fhdHead, 'data-drw="#/hosts/scm/renew"', "顶栏保留一级位：续租");
    has(fhdHead, 'id="fleet-grab-btn"', "顶栏保留一级位：自动抢卡");
    has(fhdHead, 'id="fleet-more"', "顶栏保留一级位：更多 ▾");
    ok(!scm.includes("pg-grab-btn"), "池分组标题栏不再重复渲染每池挂自动抢卡按钮");
    has(scm, 'class="fc add add-grab"', "满卡公用池尾部应渲染可点击的「满卡 · 挂自动抢卡」卡片");
    has(scm, "满卡 · 挂自动抢卡");
    has(scm, ">登记组内</button>", "未登记作业操作列按钮应使用短文案「登记组内」");
    has(scm, ">纳管自用</button>", "未登记作业操作列按钮应使用短文案「纳管自用」");
    const scmSum = (scm.match(/<div class="fsum usum[^"]*">([\s\S]*?)<\/div>/) || [])[1] || "";
    ok((scmSum.match(/class="fs\b/g) || []).length === 4, "#/hosts/scm 摘要条应去重为 4 项（手机 2×2）");
    ok(!scmSum.includes("共享盘剩"), "#/hosts/scm 摘要条不应重复展示共享盘剩");

    // 3. fleetCard 底部标签超过 3 个时按紧急度折叠为 +N（含全量 title）
    const tagCard = run(C, `(() => {
      const s = structuredClone(srvById("srv-d"));
      s.state = "idle";
      s.down = null;
      s.error = "上次连接超时";
      s.idle_h = 72;
      s.sample = {...(s.sample || {}), share: true};
      s.lease_end = D.generated + 1800;
      const fo = fops(), oldAr = fo.auto_renew, oldRec = fo.auto_recover;
      fo.auto_renew = {...(oldAr || {}), enabled: true, skip: {[s.id]: {lease_end: s.lease_end, by: "boss"}}};
      fo.auto_recover = {...(oldRec || {}), enabled: true, skip: {[s.id]: {by: "boss", t: D.generated - 60}}};
      const html = fleetCard(s);
      fo.auto_renew = oldAr;
      fo.auto_recover = oldRec;
      return html;
    })()`);
    has(tagCard, 'class="badge b-mute fc-more-tag"', "超过 3 个标签时应折叠为 +N 胶囊");
    has(tagCard, ">+", "+N 胶囊应显示折叠计数");
    has(tagCard, "本期不续", "全量标签说明应保留在悬停提示中");

    // 4. #/hosts 摘要条去重至 4 项，#/hosts/custom 独立机卡无额外的 3 个防卡顿配额 chip
    const hAll = page(C, "#/hosts");
    const allSum = (hAll.match(/<div class="fsum usum[^"]*">([\s\S]*?)<\/div>/) || [])[1] || "";
    ok((allSum.match(/class="fs\b/g) || []).length === 4, "#/hosts 摘要条应去重为 4 项");
    ok(!allSum.includes("主机形态"), "#/hosts 摘要条不应重复展示「主机形态」");
    const SCustom = structuredClone(OV);
    SCustom.hosts.push({
      ...structuredClone(OV.hosts[0]), id: "ext-q", label: "EXT-Q", standalone: true, transport: "agent",
      owner: "boss", host_kind: "personal", cpu_quota: 8, mem_quota_gb: 32, mps_vram_gb: 16, allow_shared_gpu: false,
      caps: {...OV.hosts[0].caps, link: "agent", home: ["local", "ext-q"], disk_scan: "work", platform_ops: "none", tenancy: "personal", pool: null},
      tags: [{k: "tenancy", text: "个人"}, {k: "disk", text: "本机盘"}],
    });
    const CC = accCtx(SCustom, ADMIN_ME, "#/hosts/custom");
    const hCust = page(CC, "#/hosts/custom");
    ok(!hCust.includes("CPU ≤ 8 核") && !hCust.includes("内存 ≤ 32 GiB") && !hCust.includes("MPS ≤ 16 GiB"), "#/hosts/custom 卡片不应再平铺 3 个防卡顿配额 chip");
    has(hCust, "<span>主动连 Agent</span><span>·</span><span>机主 boss</span>", "#/hosts/custom 卡片保留精简的接入方式与归属一行");

    // 5. autoOpsDrawer 默认折叠 4 个参数区 + 修改自动展开 + 底部唯一保存可同时提交 auto_config 与 guard
    const ao0 = drw(C, "#/hosts/scm/auto");
    ok(!/<details class="dfold ao-fold" data-aofold="relogin" open/.test(ao0), "默认打开自动运维抽屉时 relogin 参数区应折叠");
    ok(!/<details class="dfold ao-fold" data-aofold="guard" open/.test(ao0), "默认打开自动运维抽屉时 guard 参数区应折叠");
    ok(!/<details class="dfold ao-fold" data-aofold="renew" open/.test(ao0), "默认打开自动运维抽屉时 renew 参数区应折叠");
    ok(!/<details class="dfold ao-fold" data-aofold="recover" open/.test(ao0), "默认打开自动运维抽屉时 recover 参数区应折叠");
    has(ao0, 'class="ao-sum"', "每个区块默认展示当前生效参数摘要");
    fire(C, "input", {dataset: {acnum: "auto_renew_h"}, value: "12"});
    fire(C, "input", {id: "gdidle", value: "25"});
    const aoDirty = run(C, "autoOpsDrawer()");
    ok(/<details class="dfold ao-fold" data-aofold="renew" open/.test(aoDirty), "修改 renew 参数后对应折叠区应自动展开");
    ok(/<details class="dfold ao-fold" data-aofold="guard" open/.test(aoDirty), "修改 guard 参数后对应折叠区应自动展开");
    run(C, `BOTH_POSTS = []; fleetPost = async (act, body) => { BOTH_POSTS.push([act, body]); return fops(); }; collectNow = async () => {};`);
    await run(C, "autoSave()");
    ok(run(C, 'BOTH_POSTS.length === 2 && BOTH_POSTS[0][0] === "auto_config" && BOTH_POSTS[1][0] === "guard"'), "底部唯一保存应同时提交 auto_config 与 guard");

    // 6. 视觉缺陷 1 & 2 回归：popToggle/popMenu 立即隐藏 tooltip 且展开态不挂 data-tip；375px 窄屏 .ftab 收紧不微裁
    ok(!run(C, "scmMoreMenu()").includes('id="fleet-more" data-popmenu="scm-more" data-id="" aria-haspopup="menu" aria-expanded="false" data-tip='), "工具栏更多 ▾ 触发按钮不应挂常驻 data-tip 遮挡菜单首项");
    const tipClosed = run(C, 'popMenu("tip-demo", "1", {label: "更多", tip: "关闭态说明"}, [{label: "项1"}])');
    has(tipClosed, 'data-tip="关闭态说明"', "关闭态可按需保留 data-tip");
    const tipOpen = run(C, '(() => { POP = {k: "menu:tip-demo", id: "1"}; const s = popMenu("tip-demo", "1", {label: "更多", tip: "关闭态说明"}, [{label: "项1"}]); POP = null; return s; })()');
    ok(!tipOpen.includes('data-tip="关闭态说明"'), "菜单展开态触发按钮绝不得输出 data-tip");
    run(C, 'HIDE_N = 0; const origHide = hideTip; hideTip = () => { HIDE_N++; origHide(); }; popToggle("menu:scm-more", "", {trigger: "fleet-more"}); hideTip = origHide;');
    ok(run(C, "HIDE_N >= 1"), "popToggle 打开浮窗/菜单时必须主动调用 hideTip 收起全局提示气泡");
    run(C, "popClose()");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.bar-top\s+\.ftab\s*\{\s*padding:\s*7px\s+8px;\s*gap:\s*4px;\s*font-size:\s*13px;/.test(ovCss), "375px 窄屏 .bar-top .ftab 应适当收紧水平 padding 与 gap 避免 Colab 裁字");

    // 7. P2-1：借用主机抽屉对仅具 deploy 权限（无 ops）的内网管理员仍保留启动 worker 入口
    const SDep = structuredClone(OV);
    const hBor = SDep.hosts.find(h => h.id === "srv-b");
    hBor.worker_up = false;
    hBor.error = null;
    const DepCtx = accCtx(SDep, {name: "deployer", admin: true, entry: "lan", ops: false, write: true, scopes: ["read", "deploy"]}, "#/hosts");
    const depDrw = drw(DepCtx, "#/host-drw/srv-b");
    has(depDrw, 'data-wstart="srv-b"', "无 ops 但具 deploy 权限的内网管理员在借用主机抽屉应看到启动 worker 按钮");

    // 8. P2-2：popMenu 自动生成稳定唯一触发器 ID，菜单切换二次确认自动继承 trigger 并在取消/Esc 后回焦
    const srvDHtml = drw(C, "#/hosts/scm/srv/srv-d");
    has(srvDHtml, 'id="pm-srv-more-srv-d"', "未显式传 id 的 popMenu 应自动生成稳定唯一触发器 ID");
    const hostAHtml = drw(C, "#/host-drw/srv-a");
    has(hostAHtml, 'id="pm-host-more-srv-a"', "hostDrawer 的 popMenu 应自动生成稳定唯一触发器 ID");
    drw(C, "#/hosts/scm/srv/srv-d");
    run(C, 'POP = {k: "menu:srv-more", id: "srv-d", trigger: "pm-srv-more-srv-d"};');
    await run(C, 'fopAct("offpick", {ids: ["srv-d"]})');
    ok(run(C, 'POP?.k === "off" && POP?.id === "srv-d" && POP?.trigger === "pm-srv-more-srv-d"'), "菜单项切换二次确认浮窗必须继承原菜单触发器 ID");
    run(C, `FOCUSED_ID = null; OLD_BYID = document.getElementById.bind(document);
      document.getElementById = id => id === "pm-srv-more-srv-d" ? {focus() { FOCUSED_ID = id; }} : OLD_BYID(id);`);
    await run(C, 'fopAct("popx")');
    ok(run(C, 'POP === null && FOCUSED_ID === "pm-srv-more-srv-d"'), "取消二次确认浮窗后必须回焦原菜单触发器 ID");
    run(C, "document.getElementById = OLD_BYID;");

    // 9. P2-3：全部动作项均 disabled 时不渲染空壳「更多 ▾」按钮（但若已有 activeSub 打开仍保留）
    ok(run(C, 'popMenu("all-dis", "1", {label: "更多"}, [{label: "禁用A", disabled: true}, {label: "禁用B", disabled: true}]) === ""'), "全部菜单项均 disabled 且无已开子浮窗时不得渲染空壳按钮");
    const disWithSub = run(C, 'popMenu("all-dis", "1", {label: "更多"}, [{label: "禁用A", disabled: true}], {subPops: [{open: true, body: "确认正文", go: ""}]})');
    has(disWithSub, "确认正文", "存在已打开 activeSub 时仍应渲染供操作与关闭");

    // 10. P2-4 & P2-6：删除 gdSyncSave、grabSrvBtn、grabPoolBtn；守护输入同步刷新底栏 [data-achint]
    ok(run(C, 'typeof gdSyncSave === "undefined"'), "重复的 gdSyncSave 应已删除");
    ok(run(C, 'typeof grabSrvBtn === "undefined" && typeof grabPoolBtn === "undefined"'), "已无调用点的 grabSrvBtn 与 grabPoolBtn 应已删除");
    drw(C, "#/hosts/scm/auto");
    run(C, `ACH = {hidden: true, textContent: ""}; GDH = {hidden: true, textContent: ""}; ACS = {disabled: false, toggleAttribute(k, on) { if (k === "disabled") this.disabled = on; }};
      OLDQ = document.querySelector.bind(document);
      document.querySelector = q => q === "[data-achint]" ? ACH : q === "[data-gdhint]" ? GDH : q === "[data-acsave]" ? ACS : OLDQ(q);`);
    fire(C, "input", {id: "gdidle", value: "9999"});
    ok(run(C, '!ACH.hidden && ACH.textContent.includes("空闲多久开填") && ACS.disabled'), "守护时间输入不合法时必须同步刷新底栏 [data-achint] 校验提示并禁用保存");
    run(C, "document.querySelector = OLDQ; autoReset();");

    // 11. P2-5：合并保存部分成功时准确区分成功/失败归属、仅保留失败分组草稿并维持对应折叠展开
    fire(C, "input", {dataset: {acnum: "auto_renew_h"}, value: "12"});
    fire(C, "input", {id: "gdidle", value: "25"});
    run(C, `fleetPost = async (act, body) => { if (act === "guard") throw new Error("守护接口超时"); return {...fops(), auto_renew: {...fops().auto_renew, window_h: body.auto_renew_h}}; }; collectNow = async () => {};`);
    await run(C, "autoSave()");
    ok(run(C, 'ACFG?.draft === null && ACFG?.err === "自动运维已保存，但保活守护保存失败：守护接口超时" && GDDRAFT?.err === "守护接口超时" && String(GDDRAFT?.idle_min) === "25"'), "auto_config 成功但 guard 失败时应清空 ACFG 草稿、保留 GDDRAFT 草稿并标明部分成功错误");
    const aoPart1 = run(C, "autoOpsDrawer()");
    ok(/<details class="dfold ao-fold" data-aofold="guard" open/.test(aoPart1) && !/<details class="dfold ao-fold" data-aofold="renew" open/.test(aoPart1), "部分失败后仅失败的 guard 折叠区保持展开，已成功的 renew 折叠区自动收起");
    run(C, "autoReset();");
    fire(C, "input", {dataset: {acnum: "auto_renew_h"}, value: "18"});
    fire(C, "input", {id: "gdidle", value: "20"});
    run(C, `fleetPost = async (act, body) => { if (act === "auto_config") throw new Error("配置写入失败"); return {...fops(), guard: {...fops().guard, idle_min: body.idle_min}}; }; collectNow = async () => {};`);
    await run(C, "autoSave()");
    ok(run(C, 'GDDRAFT === null && String(ACFG?.draft?.auto_renew_h) === "18" && ACFG?.err === "保活守护已保存，但自动运维保存失败：配置写入失败"'), "guard 成功但 auto_config 失败时应清空 GDDRAFT 草稿、保留 ACFG 草稿并标明部分成功错误");

    // 12. PR #1113 审查 P1：borrowActions / workerStartMenuItem / fleetDemoteMenuItems 唯一实现共享断言
    const borParity = run(C, `(() => {
      const s = srvById("srv-b");
      const ba = borrowActions(s);
      POP = {k: "bnow", id: s.id};
      const drwNow = hostDrawer(s.id);
      const btnNow = borrowBtns(s);
      POP = null;
      const b0 = hostBorrow(s);
      const oldRet = b0.returning;
      b0.returning = true;
      const drwKeep = hostDrawer(s.id), btnKeep = borrowBtns(s);
      b0.returning = oldRet;
      return {
        hasBa: !!ba && !!ba.editItem && !!ba.nowItem,
        sameNowConfirm: drwNow.includes("停下并还") && btnNow.includes("停下并还") && drwNow.includes("停完就还给") && btnNow.includes("停完就还给"),
        sameKeepBtn: drwKeep.includes('data-fop="bkeep"') && btnKeep.includes('data-fop="bkeep"'),
        wsSame: typeof workerStartSpec === "function" && typeof workerStartMenuItem === "function" && typeof fleetDemoteMenuItems === "function",
      };
    })()`);
    ok(borParity.hasBa && borParity.sameNowConfirm && borParity.sameKeepBtn && borParity.wsSame, "borrowActions/workerStartMenuItem/fleetDemoteMenuItems 须由抽屉与按钮唯一共享：" + JSON.stringify(borParity));

    // 13. PR #1113 审查 P2：tooltip 抑制仅限展开的弹窗/菜单触发器，绝不误伤展开行 <tr aria-expanded="true"> 内部的 [data-tip]
    run(C, `RAF_Q = []; ORIG_RAF = globalThis.requestAnimationFrame; globalThis.requestAnimationFrame = fn => { RAF_Q.push(fn); return RAF_Q.length; };
      ORIG_TIP_DISP = TIP.style.display;`);
    fire(C, "mousemove", {
      dataset: {tip: "预计结束依据：近 30 分钟进度"},
      closest(sel) {
        if (sel === "[data-tip]") return this;
        if (sel === '[aria-expanded="true"]') return {tagName: "TR"};
        return null;
      },
    }, {clientX: 120, clientY: 120});
    run(C, "while (RAF_Q.length) RAF_Q.shift()();");
    ok(run(C, 'TIP.style.display === "block" && TIP.textContent === "预计结束依据：近 30 分钟进度"'), '展开的任务行 <tr aria-expanded="true"> 内部单元格的 [data-tip] 必须正常弹出提示');
    fire(C, "mousemove", {
      dataset: {tip: "不应弹出的菜单按钮提示"},
      closest(sel) {
        if (sel === "[data-tip]") return this;
        if (sel.includes('[data-popmenu][aria-expanded="true"]')) return this;
        return null;
      },
    }, {clientX: 120, clientY: 120});
    run(C, "while (RAF_Q.length) RAF_Q.shift()();");
    ok(run(C, 'TIP.style.display === "none"'), "展开态 popMenu 触发按钮必须抑制 tooltip 防遮挡");
    run(C, "globalThis.requestAnimationFrame = ORIG_RAF; TIP.style.display = ORIG_TIP_DISP;");

    // 14. PR #1113 R2 P1：srvDrawer 菜单内「续租」与一级 goRenew() 共享 goRenewSpec（风险判定、确认勾选门槛与提交按钮 100% 一致）
    const renParity = run(C, `(() => {
      const s = structuredClone(srvById("srv-d"));
      s.reserve = {ok: true};
      // (a) 在跑有风险态（FBUSY=true）：未勾 ack 时两边提交按钮均禁用且文案为「中断并续租」
      s.state = "job";
      POP = {k: "renew", id: s.id, ack: false};
      const btnLocked = goRenew(s), menuLocked = srvBtns(s);
      // (b) 勾选 ack=true 后：两边提交按钮均解除禁用
      POP = {k: "renew", id: s.id, ack: true};
      const btnAck = goRenew(s), menuAck = srvBtns(s);
      // (c) 空闲无风险态：两边均不要求勾选且按钮文案为「续租」
      s.state = "idle"; s.lw = null;
      POP = {k: "renew", id: s.id, ack: false};
      const btnIdle = goRenew(s), menuIdle = srvBtns(s);
      // (d) 菜单项 danger 标记与 FRISKY 一致
      s.state = "job";
      const spBusy = goRenewSpec(s);
      s.state = "idle";
      const spIdle = goRenewSpec(s);
      POP = null;
      const goRe = new RegExp('<button[^>]*data-fop="renew1"[^>]*>[^<]*</button>');
      return {
        lockedSame: (btnLocked.match(goRe)?.[0] || "") === (menuLocked.match(goRe)?.[0] || "") && /data-fop="renew1"[^>]*disabled/.test(menuLocked) && menuLocked.includes(">中断并续租</button>"),
        ackSame: (btnAck.match(goRe)?.[0] || "") === (menuAck.match(goRe)?.[0] || "") && !/data-fop="renew1"[^>]*disabled/.test(menuAck),
        idleSame: (btnIdle.match(goRe)?.[0] || "") === (menuIdle.match(goRe)?.[0] || "") && menuIdle.includes(">续租</button>") && !menuIdle.includes("中断并续租"),
        dangerParity: spBusy?.item?.danger === true && spIdle?.item?.danger === false,
      };
    })()`);
    ok(renParity.lockedSame && renParity.ackSame && renParity.idleSame && renParity.dangerParity,
      "srvDrawer 菜单内续租与一级 goRenew() 必须 100% 共享风险判定、确认勾选门槛与提交按钮：" + JSON.stringify(renParity));
  });

  t("overview", "#1120 算力池页双视角重设计：管理员归属条/Run:ai 排行条/按人着色卡槽/默认折叠调度卡子项目；普通用户 3 色条/实时水位摘要/3 格可用算力卡/折叠每卡水位与脱敏；空载保活防溢出", () => {
    const S = structuredClone(OV), NOW = S.generated;
    const hNode = {
      id: "srv-p8", label: "srv-p8（8卡）", pool_id: "a100", pool_label: "A100 池", worker_up: true, error: null, lease_end: NOW + 72 * 3600,
      status: {
        t: NOW - 3,
        info: {
          cpu_quota: 64, nproc: 64, cpu_used: 20.0,
          mem: {limit: 256.0, used: 102.4, anon: 80.0, src: "cgroup"},
          gpus: Array.from({length: 8}, (_, i) => ({
            i, uuid: `G-${i}`, name: "NVIDIA A100-SXM4-80GB", total: 81920,
            used: i < 5 ? 40960 : (i === 5 ? 1200 : 100), free: i < 5 ? 40960 : 80720, util: i < 5 ? 80 : 0,
          })),
        },
        running: [
          {project: "proj-a", name: "a_run", gpus: ["G-0", "G-1", "G-2", "G-3"], pid: 11, hold: false, t0: NOW - 1000, use: {cores: 12, ram: 48, vram: 163840}},
          {project: "proj-b", name: "b_run", gpus: ["G-4"], pid: 12, hold: false, t0: NOW - 800, use: {cores: 6, ram: 20, vram: 40960}},
        ],
        external: [],
        gpu_procs: [{uuid: "G-5", owner: "other", comm: "jupyter_ext", mb: 1200}],
        waiting: [], overrides: [],
      },
      busy: Array.from({length: 8}, (_, i) => ({i, now: i < 5 ? 80 : 0, m10: i < 5 ? 80 : 0, h1: i < 5 ? 75 : 0, cov: 3600})),
    };
    S.hosts = [hNode];
    S.proj_meta = {"proj-a": {title: "视觉训练", person: "Alice"}, "proj-b": {title: "语言评测", person: "Bob"}};
    S.sched = {
      ...OV.sched, use_sum: 20, cuse_sum: 20, contended: true, people_n: 2, cpeople_n: 2, cpeople_w: 3,
      projects: [
        {id: "proj-a", person: "Alice", pk: "k-a", puse: 14, pw: 2, w: 2, use: 14, cards: 4, queued: 1, waiting: 1, wait_avg: 5, wait_n: 2, focus: {until: null, hosts: null}, paused: null},
        {id: "proj-b", person: "Bob", pk: "k-b", puse: 6, pw: 1, w: 1, use: 6, cards: 1, queued: 2, waiting: 1, wait_avg: 12, wait_n: 1, focus: null, paused: {until: null, hosts: null, by: "boss"}},
      ],
    };
    const poolBase = {
      id: "a100", host_id: "pool:a100", label: "A100 池", exclusive: true,
      members: ["alice", "bob", "carol", "dave"], member_weights: {alice: 2},
      shares: [
        {user: "alice", name: "Alice", weight: 2, pct: 40, admin: false},
        {user: "bob", name: "Bob", weight: 1, pct: 20, admin: false},
        {user: "carol", name: "Carol", weight: 1, pct: 20, admin: false},
        {user: "dave", name: "Dave", weight: 1, pct: 20, admin: false},
      ],
      active_w: 3.0, total_w: 5.0, contended: true,
      user_stats: [
        {user: "alice", name: "Alice", gpus: 4.0, running: 1, queued: 1, weight: 2, deserved: 3.2, admin: false},
        {user: "bob", name: "Bob", gpus: 1.0, running: 1, queued: 2, weight: 1, deserved: 1.6, admin: false},
        {user: "carol", name: "Carol", gpus: 0.0, running: 0, queued: 0, weight: 1, deserved: 1.6, admin: false},
        {user: "dave", name: "Dave", gpus: 0.0, running: 0, queued: 0, weight: 1, deserved: 1.6, admin: false},
      ],
      hosts: [{id: "srv-p8", label: hNode.label, online: true, returned: false, drain: false, deadline: false, gpus: 8, free_gpus: 2, running: 2, queued: 3, until: null, lease_end: hNode.lease_end, util: 50, vram_used_mb: 206000, vram_total_mb: 655360}],
      online: 1, total: 1, gpus: 8, free_gpus: 2, sched_free_gpus: 2, max_free_gpus: 2,
      gpu_specs: [{gpus: 8, total: 1, online: 1, sched: 1, drain: 0, offline: 0, free_hosts: 1, max_free: 2}],
      running: 2, queued: 3,
      queue: {lists: 2, claims: {"srv-p8": 2}, backlog: 1, items: [], items_total: 3, queued_total: 3},
    };
    S.pool = {pools: [poolBase]};

    // 1. 管理员视角（LIVE=true）：归属条、紧凑水位摘要+折叠明细、Run:ai 分段条+静默折叠、按人着色卡槽+外部进程提示、调度卡默认折叠子项目
    const A = accCtx(S, ADMIN_ME);
    const admHtml = page(A, "#/pool");
    clean(admHtml, "#1120 管理员算力池页");
    has(admHtml, "pool-slim-bar"); has(admHtml, "成员已占"); has(admHtml, "在用 6 / 总 8 卡 · 空 2 卡 · 排队 3 个");
    const admBarHtml = (admHtml.split('<div class="pbar-box pool-slim-wrap">')[1] || "").split('<div class="pool-ws-grid">')[0];
    ok(admBarHtml.includes("成员已占") && admBarHtml.includes("外部/留卡") && admBarHtml.includes("空闲可调度"),
      "#1151/#1153 管理员顶部超薄总览条必须非空并渲染四类图例");
    ok(!admBarHtml.includes("Alice") && !admBarHtml.includes("Bob"), "#1151 管理员顶部总览条仅分 4 类，不再重复铺放个人姓名分段");
    has(admHtml, "成员：Alice、Bob、Carol、Dave", "池卡副标题成员列表应映射为规范人名，与归属条/排行条一致");
    has(admHtml, "实时资源水位"); has(admHtml, "算力 <b class=\"num\">50%</b>");
    const admResBox = (admHtml.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(admResBox && !admResBox.includes("data-tip="), "#1130/#1153 管理员算力池紧凑资源水位区不应包含 data-tip");
    has(admHtml, 'class="dfold pool-racks-fold"', "#1153 管理员各主机与每张卡明细也应统一默认折叠");
    ok(!admHtml.includes('class="dfold pool-racks-fold" data-pfold="racks:a100" open'), "#1153 管理员机架明细默认未展开");
    has(admHtml, "成员实时用量"); has(admHtml, 'class="pm-row"'); has(admHtml, "pm-over", "Alice 超出保底 3.2 卡应渲染超保底斜纹段");
    has(admHtml, 'class="due pm-due"', "成员排行条应渲染保底参考竖线");
    has(admHtml, ">超用</span>", "竞争期 Alice 超出保底应标超用");
    has(admHtml, ">欠用</span>", "竞争期 Bob 低于保底且在排队应标欠用");
    has(admHtml, "其余 2 人未占用（默认 ×1）", "静默默认权重成员 Carol/Dave 应默认折叠");
    ok(!admHtml.includes('class="prc-projs"'), "机架卡不应再渲染冗余底部项目标签行");
    has(tips(admHtml), "外部进程：jupyter_ext", "实时模式管理员应修复 showFull 正确展示外部进程提示");
    const aliceColor = run(A, 'poolMemColor("Alice")');
    has(admHtml, `style="--sc:${aliceColor}"`, "管理员机架卡槽应与顶部归属条统一使用 poolMemColor 按人着色");
    const admSched = run(A, "schedCard()");
    has(admSched, 'aria-expanded="false" aria-label="展开 1 个项目">1 项<span', "管理员调度卡默认折叠各人子项目");
    has(admSched, ">优先</span>", "人头行应提醒名下有优先项目");
    has(admSched, ">暂停</span>", "人头行应提醒名下有暂停项目");
    ok(!admSched.includes('data-sch="wu" data-p="proj-a"'), "未展开人头行时不展示子项目权重胶囊");
    run(A, 'schedGrpToggle("k-a")');
    const admExp = run(A, "schedCard()");
    has(admExp, 'data-sch="wu" data-p="proj-a"', "展开 Alice 后展示其子项目与权重控制");
    has(admExp, 'class="sch-child"');
    run(A, 'SCH_EXP.clear()');

    // 2. 普通用户视角（Bob）：3 色卡位条 + 1 行资源水位摘要 + 折叠脱敏 4 行明细 + 3 格可用算力卡 + 匿名化成员实时用量 + 默认折叠每卡实时水位，零泄露他人明细
    const SU = structuredClone(S);
    delete SU.proj_meta;
    SU.projects = [{...OV.projects[1], id: "proj-b", title: "语言评测", owner: "bob"}];
    SU.colors = {"proj-b": "#378ADD"};
    SU.hosts[0].status.running = [
      {other: true, project: null, name: null, gpus: ["G-0", "G-1", "G-2", "G-3"], hold: false},
      {project: "proj-b", name: "b_run", gpus: ["G-4"], pid: 12, hold: false, t0: NOW - 800, use: {cores: 6, ram: 20, vram: 40960}},
    ];
    SU.hosts[0].status.gpu_procs = [];
    SU.sched = {...SU.sched, projects: [SU.sched.projects[1]]};
    const uPoolObj = {...poolBase};
    delete uPoolObj.members;
    delete uPoolObj.shares;
    delete uPoolObj.member_weights;
    uPoolObj.user_stats = [
      {anon: true, gpus: 4.0, queued: 1, active: true},
      {self: true, user: "bob", name: "Bob", gpus: 1.0, running: 1, queued: 2, weight: 1, deserved: 1.6, active: true},
    ];
    uPoolObj.idle_other_count = 2;
    uPoolObj.my_stat = {gpus: 1.0, running: 1, queued: 2, weight: 1, deserved_all: 1.6, deserved_active: 2.7};
    SU.pool = {pools: [uPoolObj]};
    const bobMe = {...OWNER_ME, name: "bob", fleet_person: "Bob", admin: false, own: ["proj-b"], pools: ["pool:a100"], pool_member: true};
    const U = accCtx(SU, bobMe);
    const usrHtml = page(U, "#/pool");
    clean(usrHtml, "#1120/#1130 普通用户算力池页");
    has(usrHtml, "pool-slim-bar"); has(usrHtml, "我的在用"); has(usrHtml, "他人占用"); has(usrHtml, "空闲可立跑");
    has(usrHtml, "全池排队 3 个");
    has(usrHtml, "实时资源水位"); has(usrHtml, "算力 <b class=\"num\">50%</b>");
    const usrResBox = (usrHtml.match(/<div class="pool-res-box">[\s\S]*?<\/div><\/div>/) || [])[0] || "";
    ok(usrResBox && !usrResBox.includes("data-tip="), "#1130/#1153 普通用户算力池紧凑资源水位区不应包含 data-tip");
    has(usrHtml, "我的可用算力"); has(usrHtml, "在用 1 卡 · 排队 2 个");
    has(usrHtml, "空 2 卡"); has(usrHtml, "提交即跑"); has(usrHtml, "单机最多连空 2 卡 · 全池排队 3 个");
    has(usrHtml, "竞争保底约 1.6 卡"); has(usrHtml, "按当前活跃人约 2.7 卡"); has(usrHtml, "池闲时可突发用满 8 卡");
    has(usrHtml, "成员实时用量"); has(usrHtml, "他人已匿名 · 本人实色保底内、斜纹突发、竖线保底参考");
    has(usrHtml, "其余 2 位成员当前未占用");
    ok(!usrHtml.includes("pool-idle-mems"), "普通用户静默他人只展示纯计数，不渲染可展开列表");
    const pmListHtml = (usrHtml.split('<div class="pm-list">')[1] || "").split('</div><div class="pm-idle-note')[0];
    const uSelfRow = pmListHtml.split('<div class="pm-row').find(s => s.startsWith(' is-self"')) || "";
    const uAnonRow = pmListHtml.split('<div class="pm-row').find(s => s.startsWith(' is-anon"')) || "";
    has(uSelfRow, ">Bob<"); has(uSelfRow, 'pm-me">你</span>'); has(uSelfRow, 'class="due pm-due"'); has(uSelfRow, ">欠用</span>");
    const bobSelfCol = run(U, 'poolMemColor("Bob")');
    has(uSelfRow, `background-color:${bobSelfCol}`);
    has(uSelfRow, `style="--pc:${bobSelfCol}"`);
    has(uAnonRow, "其他成员 1"); has(uAnonRow, 'pm-anon-av num"'); has(uAnonRow, "hatch"); has(uAnonRow, '排 <b class="num">1</b>');
    ok(!/\bpm-w\b/.test(uAnonRow) && !/\bpm-due\b/.test(uAnonRow) && !/\bpm-dev\b/.test(uAnonRow) && !uAnonRow.includes("超用") && !uAnonRow.includes("欠用") && !uAnonRow.includes("突发"),
      "匿名他人行绝不得展示权重、保底参考竖线或竞争态徽章");
    ok(!tips(uAnonRow).includes("权重") && !tips(uAnonRow).includes("保底"), "匿名他人行悬停绝不得含权重或保底信息");
    ok(usrHtml.indexOf("pool-my-grid") < usrHtml.indexOf("pm-sec"), "匿名成员实时用量应位于我的可用算力 3 格正下方");
    has(usrHtml, "各主机与每张卡明细"); has(usrHtml, 'class="dfold pool-racks-fold"');
    ok(!usrHtml.includes("pool-wbar"), "普通用户不渲染管理员全员彩虹权重条");
    ok(!usrHtml.includes("Alice") && !usrHtml.includes("Carol") && !usrHtml.includes("Dave") && !usrHtml.includes("proj-a") && !usrHtml.includes("视觉训练"),
      "普通用户算力池页及悬停绝不得泄露他人姓名或项目名");
    // 普通用户 0 卡对比态、全池真空闲态、外部占满（成员 0 占用不误称全池空闲）与老快照降级态
    const SUZero = structuredClone(SU);
    SUZero.pool.pools[0].user_stats = [
      {anon: true, gpus: 4.0, queued: 1, active: true},
      {self: true, user: "bob", name: "Bob", gpus: 0.0, running: 0, queued: 0, weight: 1, deserved: 1.6, active: false},
    ];
    const zeroUsrHtml = page(accCtx(SUZero, bobMe), "#/pool");
    has(zeroUsrHtml, 'class="pm-row is-self"', "他人占卡而本人 0 卡时仍展示本人行便于对比");
    has(zeroUsrHtml, "其他成员 1");
    const SUIdle = structuredClone(SU);
    SUIdle.pool.pools[0].free_gpus = 8; SUIdle.pool.pools[0].sched_free_gpus = 8;
    SUIdle.pool.pools[0].user_stats = [{self: true, user: "bob", name: "Bob", gpus: 0.0, running: 0, queued: 0, weight: 1, deserved: 1.6, active: false}];
    SUIdle.pool.pools[0].idle_other_count = 3;
    const idleUsrHtml = page(accCtx(SUIdle, bobMe), "#/pool");
    has(idleUsrHtml, "当前全池空闲，暂无成员占卡或排队");
    ok(!idleUsrHtml.includes("其余 3 位成员当前未占用"), "全池空闲态不重复渲染底部未占用计数");
    // 外部占用占满全部 8 卡但成员均无占卡/排队：双视角均只写「暂无成员占卡或排队」，绝不误称「当前全池空闲」
    const SUExtFull = structuredClone(SUIdle);
    SUExtFull.pool.pools[0].free_gpus = 0; SUExtFull.pool.pools[0].sched_free_gpus = 0;
    const extUsrHtml = page(accCtx(SUExtFull, bobMe), "#/pool");
    has(extUsrHtml, "暂无成员占卡或排队");
    ok(!extUsrHtml.includes("当前全池空闲"), "外部占满时普通用户绝不得误称当前全池空闲");
    const SAExtFull = structuredClone(S);
    SAExtFull.pool.pools[0].free_gpus = 0; SAExtFull.pool.pools[0].sched_free_gpus = 0;
    SAExtFull.pool.pools[0].user_stats = SAExtFull.pool.pools[0].user_stats.map(r => ({...r, gpus: 0, running: 0, queued: 0, weight: 1, active: false}));
    const extAdmHtml = page(accCtx(SAExtFull, ADMIN_ME), "#/pool");
    has(extAdmHtml, "暂无成员占卡或排队");
    ok(!extAdmHtml.includes("当前全池空闲"), "外部占满时管理员绝不得误称当前全池空闲");

    // 3. 空载三组保活判定（P2 #8：无保活 / 部分保活 / 全部保活），仅全部有效卡均为保活时标「（仅保活）」
    const mkKa = busy => {
      const x = structuredClone(S);
      x.hosts[0].status.running = []; x.hosts[0].status.gpu_procs = [];
      x.hosts[0].busy = busy;
      x.pool.pools[0].free_gpus = 8; x.pool.pools[0].sched_free_gpus = 8; x.pool.pools[0].running = 0; x.pool.pools[0].queued = 0;
      x.pool.pools[0].queue.queued_total = 0; x.pool.pools[0].contended = false;
      x.pool.pools[0].user_stats = x.pool.pools[0].user_stats.map(r => ({...r, gpus: 0, running: 0, queued: 0, weight: 1}));
      return page(accCtx(x, ADMIN_ME), "#/pool");
    };
    const htmlAllKa = mkKa(Array.from({length: 8}, (_, i) => ({i, now: 0, m10: 0, h1: 0, cov: 3600, ka: 90})));
    clean(htmlAllKa, "#1120 全部保活态");
    has(htmlAllKa, "空闲可调度 <b class=\"num\">8</b> 卡"); has(htmlAllKa, "（仅保活）", "全部有效卡均为保活时才标（仅保活）");
    has(htmlAllKa, "当前全池空闲，暂无成员占卡或排队");
    const htmlPartKa = mkKa(Array.from({length: 8}, (_, i) => ({i, now: 0, m10: 0, h1: 0, cov: 3600, ...(i < 4 ? {ka: 90} : {})})));
    ok(!htmlPartKa.includes("（仅保活）"), "部分卡保活时绝不误标（仅保活）");
    const htmlNoKa = mkKa(Array.from({length: 8}, (_, i) => ({i, now: 0, m10: 0, h1: 0, cov: 3600})));
    ok(!htmlNoKa.includes("（仅保活）"), "无保活空载绝不误标（仅保活）");

    // 4. drain 排空空卡绝不承诺「提交即跑」（P1 #4）+ 单池 contended 不串用全局（P2 #5）+ 40 字长池名防溢出（P2 #11）
    const SD = structuredClone(SU);
    SD.pool.pools[0].label = "这是一个恰好四十个中文字符的合法算力池名称用来验证三百七十五像素窄屏绝不横向溢出";
    SD.pool.pools[0].free_gpus = 4; SD.pool.pools[0].sched_free_gpus = 0; SD.pool.pools[0].max_free_gpus = 0;
    SD.pool.pools[0].hosts[0].drain = true; SD.pool.pools[0].hosts[0].free_gpus = 4;
    const drainUsrHtml = page(accCtx(SD, {...OWNER_ME, name: "bob", fleet_person: "Bob", admin: false, own: ["proj-b"], pools: ["pool:a100"], pool_member: true}), "#/pool");
    clean(drainUsrHtml, "#1120 drain 排空普通用户");
    has(drainUsrHtml, "暂无可调度空卡（排空中）"); has(drainUsrHtml, "可调度 0 卡");
    ok(!drainUsrHtml.includes("提交即跑"), "drain 主机空卡绝不能承诺提交即跑");
    const SNC = structuredClone(S);
    SNC.sched.contended = true;
    SNC.pool.pools[0].contended = false;
    const NC_SCOPE_TIP = "仅计本池主机，按显存与算力主瓶颈折算（独占或满载记 1 卡），不含借用机";
    const HOST_SCOPE_TIP = "仅计本机，按显存与算力主瓶颈折算（独占或满载记 1 卡），不含借用机";
    ok(run(A, "gpuNum(0.25)") === "0.25" && run(A, "gpuNum(0.75)") === "0.75" && run(A, "gpuNum(0.5)") === "0.5" && run(A, "gpuNum(1)") === "1",
      "#1565 gpuNum 应精确显示 2 位占卡小数且整数无尾零");
    has(tips(admHtml), NC_SCOPE_TIP, "#1565 管理员池页占卡提示应说明仅计本池主机、按显存与算力主瓶颈折算、不含借用机");
    has(tips(usrHtml), NC_SCOPE_TIP, "#1565 普通用户池页占卡提示应说明仅计本池主机、按显存与算力主瓶颈折算、不含借用机");
    const SHalf1565 = structuredClone(S);
    SHalf1565.pool.pools[0].gpus = 1; SHalf1565.pool.pools[0].free_gpus = 0; SHalf1565.pool.pools[0].sched_free_gpus = 0;
    SHalf1565.pool.pools[0].user_stats = [{user: "alice", name: "Alice", gpus: 0.5, running: 1, queued: 0, weight: 1, deserved: 0.5, active: true}];
    const partAdmHtml = page(accCtx(SHalf1565, ADMIN_ME), "#/pool");
    clean(partAdmHtml, "#1565 半满非独占卡管理员视图");
    has(partAdmHtml, "成员已占 <b class=\"num\">0.5</b> 卡");
    has(tips(partAdmHtml), "未满卡余量", "#1565 未满卡差额提示应含未满卡余量");
    const partHome = page(accCtx(structuredClone(SU), bobMe), "#/");
    has(tips(partHome), "仅计各池主机，按显存与算力主瓶颈折算（独占或满载记 1 卡），不含借用机", "#1565 总览配额卡提示应说明池占卡口径");
    const SShared = structuredClone(S);
    SShared.pool.pools[0].sharedHost = true;
    has(tips(page(accCtx(SShared, ADMIN_ME), "#/pool")), HOST_SCOPE_TIP, "#1565 共享主机视图占卡提示应标明仅计本机");
    const ncHtml = page(accCtx(SNC, ADMIN_ME), "#/pool");
    has(ncHtml, ">突发</span>", "单池 contended=false 时超保底只标突发，绝不串用全局 sched.contended 误标超用");
    ok(!ncHtml.includes(">超用</span>"), "单池无竞争时不标超用");

    // 5. #1151 算力池清晰度补强：竞争顺位打通（管理员/普通用户本人）、满载预计最早空卡与拼卡最大可用显存、近 24h 算力与新机退化、普通用户严格匿名
    const S1151 = structuredClone(S);
    S1151.pool.pools[0].crank_n = 2;
    S1151.pool.pools[0].hl_h = 24;
    S1151.pool.pools[0].gpu_models = [{name: "NVIDIA RTX A6000", total_mb: 49140, count: 4}, {name: "NVIDIA GeForce RTX 4090", total_mb: 24564, count: 4}];
    S1151.pool.pools[0].max_card_free_mb = 32768;
    S1151.pool.pools[0].alloc_24h = 99.6;
    S1151.pool.pools[0].alloc_24h_cov = 3600;
    S1151.pool.pools[0].util_24h = 67.6;
    S1151.pool.pools[0].util_24h_cov = 86400;
    S1151.pool.pools[0].user_stats[0].puse = 14.0;
    S1151.pool.pools[0].user_stats[0].crank = 2;
    S1151.pool.pools[0].user_stats[1].puse = 4.0;
    S1151.pool.pools[0].user_stats[1].crank = 1;
    S1151.sched.crank_n = 2;
    S1151.sched.projects[0].crank = 2;
    S1151.sched.projects[1].crank = 1;
    // 同一快照在总览与池卡显示同一枚灯，空闲但不可调度的卡不算可立跑。
    for (const [patch, level, label] of [
      [{sched_free_gpus: 2}, "ok", "可立跑"],
      [{shareable_cards: 1, queue: {backlog: 0}}, "ok", "可拼卡"],
      [{shareable_cards: 1}, "warn", "可拼 · 有排队"],
      [{next_free_ts: NOW + 3600, shareable_cards: 1, shareable_max_free_mb: 8192, drain_ts: NOW + 7200}, "warn", "约60 分钟空卡"],
      [{drain_ts: NOW + 7200}, "warn", "轻排队"],
      [{next_free_ts: NOW + 3601, drain_ts: NOW + 7201}, "bad", "较拥挤"],
      [{next_free_ts: NOW, drain_ts: NOW - 1}, "bad", "满载排队"],
      [{online: 0}, "off", "暂不可用"],
      [{gpus: 0}, "off", "暂不可用"],
      [{running: 0}, "off", "暂不可用"],
    ]) {
      const snapshot = structuredClone(SU);
      Object.assign(snapshot.pool.pools[0], {sched_free_gpus: 0}, patch);
      for (const route of ["#/", "#/pool"]) {
        const html = page(accCtx(snapshot, bobMe, route), route);
        const head = html.split(route === "#/" ? 'class="hp-item"' : 'class="chd wrap pool-top-hd"')[1].split(route === "#/" ? "</a>" : "</div>")[0];
        const lights = head.match(/<span class="pool-load [^>]+>[^<]+<\/span>/g) || [];
        ok(lights.length === 1, route + " 每池一枚灯");
        has(lights[0], 'pool-load-' + level + '"');
        has(lights[0], ">" + label + "</span>");
        const hint = tips(lights[0]);
        has(hint, "可立跑 " + (patch.sched_free_gpus || 0) + " 卡");
        has(hint, "共享清单积压");
        if (patch.shareable_max_free_mb) {
          has(hint, "1 卡可拼（单卡最多剩 8.0 GiB）");
          has(hint, "全池排队 3 项，共享清单积压 1 行");
          has(hint, "预计最早"); has(hint, "清队");
        }
        if (patch.next_free_ts === NOW) ok(!hint.includes("预计"), "过期预测不显示");
      }
    }
    const adm1151 = page(accCtx(S1151, ADMIN_ME), "#/pool");
    clean(adm1151, "#1151 管理员算力池页");
    has(adm1151, "4×A6000 48G + 4×RTX 4090 24G", "异构卡型汇总应含卡型与单卡显存");
    has(adm1151, "单卡最大剩 32 GiB", "部分占用可拼卡应显示单卡最大剩显存");
    has(tips(adm1151), "拼卡只算一张");
    has(adm1151, "近 24h 占卡 <b class=\"num\">100%</b> · 算力 <b class=\"num\">68%</b>", "采样覆盖充足应展示近 24h 算力");
    const admPm1151 = (adm1151.split('<div class="pm-list">')[1] || "").split('</div><details')[0];
    const admSch1151 = (adm1151.split('<table class="schtbl">')[1] || "").split('</table>')[0];
    ok(admPm1151.includes(">#1</span>") && admPm1151.includes(">#2</span>"), "成员实时用量行必须独立包含竞争顺位 #1 与 #2");
    ok(admSch1151.includes(">#1</span>") && admSch1151.includes(">#2</span>"), "调度表人头行必须独立包含竞争顺位 #1 与 #2");
    has(tips(adm1151), "竞争期衰减卡·时 ÷ 人员权重（24h 减半），越小越优先放行");
    // 新机采样覆盖不足 1 小时（d1cov < 3600）绝不显示假 0% 近 24h 算力
    const SNew = structuredClone(S1151);
    SNew.pool.pools[0].util_24h = 0.0;
    SNew.pool.pools[0].util_24h_cov = 600;
    has(page(accCtx(SNew, ADMIN_ME), "#/pool"), '近 24h 占卡 <b class="num">100%</b></span>');
    SNew.pool.pools[0].alloc_24h_cov = 3599;
    const newHtml = page(accCtx(SNew, ADMIN_ME), "#/pool");
    ok(!newHtml.includes("pool-top-u24"), "采样覆盖不足 1 小时的新机不得显示假 0% 近 24h 算力");
    // 普通用户满载态：显示竞争顺位 #1 / 2、竞争期衰减账面、预计最早空卡时间、可拼卡单卡最大剩显存；匿名他人行绝不露顺位/权重/姓名
    const SU1151 = structuredClone(SU);
    SU1151.pool.pools[0].free_gpus = 0;
    SU1151.pool.pools[0].sched_free_gpus = 0;
    SU1151.pool.pools[0].crank_n = 2;
    SU1151.pool.pools[0].hl_h = 24;
    SU1151.pool.pools[0].gpu_models = [{name: "NVIDIA RTX A6000", total_mb: 49140, count: 8}];
    SU1151.pool.pools[0].max_card_free_mb = 30720;
    SU1151.pool.pools[0].next_free_ts = NOW + 18 * 60;
    SU1151.pool.pools[0].util_24h = 72.0;
    SU1151.pool.pools[0].util_24h_cov = 86400;
    SU1151.pool.pools[0].my_stat = {...SU1151.pool.pools[0].my_stat, puse: 4.0, crank: 1, crank_n: 2};
    SU1151.pool.pools[0].user_stats = [
      {anon: true, gpus: 4.0, queued: 1, active: true},
      {self: true, user: "bob", name: "Bob", gpus: 1.0, running: 1, queued: 2, weight: 1, deserved: 1.6, active: true, puse: 4.0, crank: 1},
    ];
    SU1151.sched.crank_n = 2;
    SU1151.sched.projects[0].crank = 1;
    const usr1151 = page(accCtx(SU1151, bobMe), "#/pool");
    clean(usr1151, "#1151 普通用户满载算力池页");
    has(usr1151, "竞争顺位 #1 / 2", "普通用户我的占用卡应显示本人竞争顺位");
    has(usr1151, "竞争期 4.0 卡·时（24h 减半）", "普通用户我的占用卡与份额条应显性展示竞争期衰减账面");
    has(usr1151, "预计约 18 分钟后空出首卡", "满载且有有效预计结束时间时应展示最早空卡预计");
    has(usr1151, "单卡最大剩 30 GiB", "满载但存在非独占拼卡余量时应醒目提示单卡最大剩显存");
    has(usr1151, "8×A6000 48G", "普通用户池卡头展示卡型汇总");
    has(usr1151, "近 24h 算力 <b class=\"num\">72%</b>");
    const pm1151 = (usr1151.split('<div class="pm-list">')[1] || "").split('</div><div class="pm-idle-note')[0];
    const uSelf1151 = pm1151.split('<div class="pm-row').find(s => s.startsWith(' is-self"')) || "";
    const uAnon1151 = pm1151.split('<div class="pm-row').find(s => s.startsWith(' is-anon"')) || "";
    ok(uSelf1151.length > 0 && uAnon1151.length > 0, "普通用户成员实时用量必须同时渲染本人行与匿名他人行");
    has(uSelf1151, ">#1</span>", "普通用户成员实时用量中仅本人行显示顺位徽章");
    ok(!uAnon1151.includes("fair-rk") && !/#\d+/.test(uAnon1151), "匿名他人行绝不得暴露顺位徽章");
    ok(!usr1151.includes("Alice") && !usr1151.includes("Carol") && !usr1151.includes("Dave"), "普通用户页面绝不得泄露他人姓名");
    // 审计回归：16383 MiB 向下取整为 15 GiB；util_24h=null 不从 hosts.busy 复活；多池不将全局公平进度混标为本池进度；旧快照 pool_only=false 不跨作用域回填顺位；静默成员有顺位在芯片可见
    const SFloor = structuredClone(SU1151);
    SFloor.pool.pools[0].max_card_free_mb = 16383;
    SFloor.pool.pools[0].util_24h = null;
    SFloor.pool.pools[0].util_24h_cov = 0;
    const flHtml = page(accCtx(SFloor, bobMe), "#/pool");
    has(flHtml, "单卡最大剩 15 GiB", "16383 MiB 可调度余量应向下取整为 15 GiB");
    ok(!flHtml.includes("单卡最大剩 16 GiB"), "可调度余量不得四舍五入虚报 16 GiB");
    has(tips(flHtml), "按 worker 记账估算", "显存余量提示应说明按 worker 记账估算与准入条件");
    ok(!flHtml.includes("近 24h 算力"), "后端显式 util_24h=null 时前端不得回退复活 24h 利用率");
    const SMultiU = structuredClone(SU1151);
    SMultiU.pool.pools.push({...structuredClone(SU1151.pool.pools[0]), id: "p2", host_id: "pool:p2", label: "池2"});
    SMultiU.pool.pools[0].my_stat = {...SMultiU.pool.pools[0].my_stat, puse: 1.0, crank: 1, crank_n: 2};
    SMultiU.sched = {...SMultiU.sched, pool_only: true, cuse_sum: 100, cpeople_n: 2, cpeople_w: 2, contended: true,
      projects: [{...SMultiU.sched.projects[0], puse: 90, pw: 1, crank: 2}]};
    const multiUHtml = page(accCtx(SMultiU, bobMe), "#/pool");
    has(multiUHtml, "竞争顺位 #1 / 2");
    ok(!multiUHtml.includes("本池竞争中 · 公平进度偏高"), "多池场景绝不得把全局进度偏高混标为本池竞争进度");
    // 权限裁剪仅可见 1 个池且本池 crank_n=0/hl_h=null（如异池 share 或全站双池）：绝不得把全局 D.sched 顺位/进度标成本池
    const STrimU = structuredClone(SU1151);
    STrimU.pool.pools[0].crank_n = 0;
    STrimU.pool.pools[0].hl_h = null;
    delete STrimU.pool.pools[0].my_stat.crank;
    delete STrimU.pool.pools[0].my_stat.crank_n;
    delete STrimU.pool.pools[0].my_stat.puse;
    STrimU.pool.pools[0].user_stats.forEach(r => { delete r.crank; delete r.puse; });
    STrimU.sched = {...STrimU.sched, pool_only: true, cuse_sum: 100, cpeople_n: 2, cpeople_w: 2, crank_n: 2, contended: true,
      projects: [{...STrimU.sched.projects[0], puse: 90, pw: 1, crank: 2}]};
    const trimUHtml = page(accCtx(STrimU, bobMe), "#/pool");
    const trimMyGrid = (trimUHtml.split('<div class="pool-my-grid"')[1] || "").split('<div class="pm-sec">')[0];
    ok(trimMyGrid.length > 0 && trimMyGrid.includes("我的占用"), "普通用户可用算力三格必须渲染");
    ok(!trimMyGrid.includes("竞争顺位 #") && !trimMyGrid.includes("竞争期 90.0") && !trimMyGrid.includes("公平进度偏高"),
      "#1151 P1-A：用户仅见 1 池且本池无顺位时，严禁把全局 D.sched 顺位或进度回填成「本池」");
    // 旧快照 pool_only=false（带可命中 pk）不回填；对照 pool_only=true（同 pk）正常回填
    const SOldNoPoolOnly = structuredClone(S1151);
    delete SOldNoPoolOnly.pool.pools[0].crank_n;
    SOldNoPoolOnly.pool.pools[0].user_stats[0].pk = "k-a";
    SOldNoPoolOnly.pool.pools[0].user_stats[1].pk = "k-b";
    SOldNoPoolOnly.pool.pools[0].user_stats.forEach(r => { delete r.crank; });
    SOldNoPoolOnly.sched.pool_only = false;
    const oldAdmHtml = page(accCtx(SOldNoPoolOnly, ADMIN_ME), "#/pool");
    const oldPm = (oldAdmHtml.split('<div class="pm-list">')[1] || "").split('</div><details')[0];
    ok(oldPm.length > 0 && !oldPm.includes("fair-rk"), "旧快照 pool_only=false 时即便 pk 匹配也不得跨作用域回填池内顺位");
    const SOldPoolOnly = structuredClone(SOldNoPoolOnly);
    SOldPoolOnly.sched.pool_only = true;
    const oldOkHtml = page(accCtx(SOldPoolOnly, ADMIN_ME), "#/pool");
    const oldOkPm = (oldOkHtml.split('<div class="pm-list">')[1] || "").split('</div><details')[0];
    ok(oldOkPm.includes(">#1</span>") && oldOkPm.includes(">#2</span>"), "旧快照单池且 pool_only=true 且 pk 精确命中时应正常回填顺位");
    has(tips(oldOkPm), "全局竞争顺位", "旧快照从全局 D.sched 回填顺位时必须标明全局口径，不得冒充本池竞争顺位");
    ok(!tips(oldOkPm).includes("本池竞争顺位"), "旧快照回填顺位提示不得写作本池竞争顺位");
    // schedOn() 尊重 gpu_active=false，不把纯 CPU 排队重新计入竞争分母 ctotW
    const SCpuOn = structuredClone(S1151);
    SCpuOn.sched.cpeople_n = 2;
    SCpuOn.sched.cpeople_w = 3;
    SCpuOn.sched.projects.push({...SCpuOn.sched.projects[1], id: "proj-cpu", person: "Carol", pk: "k-c", puse: 0, pw: 1, cards: 0, queued: 2, waiting: 1, gpu_active: false});
    const cpuOnRes = run(accCtx(SCpuOn, ADMIN_ME), "(() => { const x = schedOn(); return {cn: x.cn, ctotW: x.ctotW, hasCpu: x.con.some(p => p.id === 'proj-cpu')}; })()");
    ok(cpuOnRes.cn === 2 && cpuOnRes.ctotW === 3 && !cpuOnRes.hasCpu, "gpu_active=false 的纯 CPU 排队项目不得混入 schedOn().con 或撑大 ctotW");
    const SIdleRk = structuredClone(S1151);
    SIdleRk.pool.pools[0].crank_n = 3;
    SIdleRk.pool.pools[0].user_stats.push({user: "erin", name: "Erin", gpus: 0, running: 0, queued: 0, weight: 1, deserved: 1.6, active: false, puse: 0.5, crank: 1});
    const idleRkHtml = page(accCtx(SIdleRk, ADMIN_ME), "#/pool");
    has(idleRkHtml, 'pm-ichip', "静默默认权重成员芯片应存在");
    has(idleRkHtml, 'Erin <span class="badge b-ok num fair-rk">#1</span>', "带竞争顺位的静默成员在折叠芯片中应露出顺位");

    // 5. 管理员仅 1 活跃人仍按人折叠 + 从 2 降到 1 刷新保态 + 他人项目显示中文标题不裸露 ID + 账号→人名映射且人员展示名重名不串人
    const S1 = structuredClone(S);
    S1.projects = [{...OV.projects[0], id: "proj-a", title: "视觉训练", owner: "alice"}];
    delete S1.proj_meta["proj-a"]; // 仅靠 owner="alice" 经 poolAccountLabel 统一映射为 Alice
    S1.sched.projects[0].person = "Alice";
    const C1 = accCtx(S1, ADMIN_ME);
    const h1a = page(C1, "#/pool");
    has(h1a, `style="--sc:${run(C1, 'poolMemColor("Alice")')}"`, "无 proj_meta 时 owner 经 poolAccountLabel 映射为 Alice 保持顶部与机架同色");
    has(tips(run(C1, "schedCard()")), "Alice 名下竞争期用量合计", "schedCard 汇总条 tooltip 直接使用人员展示名 Alice");
    // 重名防串人：账号 amy->Bob、账号 bob->Carol 时，已是人员展示名的 Bob 绝不二次映射到 Carol
    const SCol = structuredClone(S);
    SCol.accounts = [{name: "amy", person: "Bob"}, {name: "bob", person: "Carol"}];
    SCol.proj_meta["proj-a"] = {title: "视觉训练", person: "Bob"};
    SCol.sched.projects[0].person = "Bob";
    SCol.pool.pools[0].members = ["amy", "bob"];
    SCol.pool.pools[0].shares = [{user: "amy", name: "Bob", weight: 1, pct: 50}, {user: "bob", name: "Carol", weight: 1, pct: 50}];
    SCol.pool.pools[0].user_stats = [
      {user: "amy", name: "Bob", gpus: 4, running: 2, queued: 0, weight: 1, deserved: 4, active: true},
      {user: "bob", name: "Carol", gpus: 0, running: 0, queued: 1, weight: 1, deserved: 4, active: true},
    ];
    const CCol = accCtx(SCol, ADMIN_ME);
    const hCol = page(CCol, "#/pool");
    has(hCol, "成员：Bob、Carol", "池卡副标题登录账号经 poolAccountLabel 映射为人员展示名");
    ok(run(CCol, 'poolPersonOfProject("proj-a", D.pool.pools[0])') === "Bob", "proj_meta.person=Bob 绝不得被账号 bob->Carol 二次串人");
    has(tips(run(CCol, "schedCard()")), "Bob 名下竞争期用量合计", "schedCard 的 who() 绝不得把人员名 Bob 二次串成 Carol");
    run(C1, 'schedGrpToggle("k-b")');
    has(run(C1, "schedCard()"), "语言评测", "他人项目不在 D.projects 时应显示 proj_meta 中文标题而非裸 ID");
    run(C1, 'SCH_EXP.clear(); schedGrpToggle("k-a")');
    run(C1, 'D.sched.projects = [D.sched.projects[0]]; D.sched.people_n = 1; D.sched.cpeople_n = 1;');
    const afterDrop = run(C1, "schedCard()");
    has(afterDrop, 'class="sch-pp open"', "活跃人从 2 降到 1 后管理员仍按人分组且保持 k-a 展开态");
    has(afterDrop, "视觉训练", "他人项目展开后应显示中文标题");
    ok(!afterDrop.includes('data-sch="wu" data-p="proj-a"'), "他人项目（owner=alice）管理员不得渲染调权按钮");
    run(C1, 'SCH_EXP.clear();');
    has(run(C1, "schedCard()"), 'aria-expanded="false" aria-label="展开 1 个项目">1 项<span', "仅 1 位成员时管理员调度卡收起后默认折叠子项目");

    // 6. 老快照降级 + active 严格判定欠用（纯 CPU/离线 stale/老快照缺 active 不误标欠用；0 卡在线 GPU 排队 active=true 正常标欠用）
    const SStale = structuredClone(S);
    SStale.pool.pools[0].user_stats[2] = {...SStale.pool.pools[0].user_stats[2], running: 1, queued: 1, active: false};
    SStale.pool.pools[0].user_stats[3] = {...SStale.pool.pools[0].user_stats[3], gpus: 0, queued: 2, active: true};
    const staleAdmHtml = page(accCtx(SStale, ADMIN_ME), "#/pool");
    const carolRow = staleAdmHtml.split('<div class="pm-row">').find(s => s.includes(">Carol<")) || "";
    const daveRow = staleAdmHtml.split('<div class="pm-row">').find(s => s.includes(">Dave<")) || "";
    ok(carolRow.includes('排 <b class="num">1</b>') && !carolRow.includes(">欠用</span>"),
      "纯 CPU 或离线 stale 排队成员（active=false）绝不得在竞争期误标欠用");
    ok(daveRow.includes('排 <b class="num">2</b>') && daveRow.includes(">欠用</span>"),
      "0 占卡但有在线未阻塞 GPU 排队的活跃成员（active=true）在竞争期应标欠用");
    const SNoAct = structuredClone(S);
    SNoAct.pool.pools[0].user_stats[2] = {user: "carol", name: "Carol", gpus: 0, running: 0, queued: 2, weight: 1, deserved: 1.6};
    const noActRow = page(accCtx(SNoAct, ADMIN_ME), "#/pool").split('<div class="pm-row">').find(s => s.includes(">Carol<")) || "";
    ok(!noActRow.includes(">欠用</span>"), "缺 active 的老快照回退保守只认 gpus>0，不把 queued>0 误标欠用");
    // 7. 部分排空（8 物理空卡：4 可调度 + 4 排空）：双视角卡位条分画 .pseg-free 与 .pseg-drain，不误写「全部 8 卡空闲」
    const SPart = structuredClone(S);
    SPart.hosts[0].status.running = [];
    SPart.pool.pools[0].gpus = 8; SPart.pool.pools[0].free_gpus = 8; SPart.pool.pools[0].sched_free_gpus = 4; SPart.pool.pools[0].max_free_gpus = 4;
    SPart.pool.pools[0].user_stats = SPart.pool.pools[0].user_stats.map(r => ({...r, gpus: 0, running: 0, queued: 0, active: false}));
    const partAdm = page(accCtx(SPart, ADMIN_ME), "#/pool");
    has(partAdm, "pseg-free"); has(partAdm, "pseg-drain"); has(partAdm, "排空空卡 <b class=\"num\">4</b> 卡");
    ok(!partAdm.includes("全部 8 卡空闲"), "部分排空时管理员卡位条绝不得写全部 8 卡空闲");
    const SPartU = structuredClone(SU);
    SPartU.pool.pools[0].gpus = 8; SPartU.pool.pools[0].free_gpus = 8; SPartU.pool.pools[0].sched_free_gpus = 4; SPartU.pool.pools[0].max_free_gpus = 4;
    SPartU.pool.pools[0].my_stat = {gpus: 0, running: 0, queued: 0, weight: 1, deserved_all: 1.6, deserved_active: 8.0};
    const partUsr = page(accCtx(SPartU, {...OWNER_ME, name: "bob", fleet_person: "Bob", admin: false, own: ["proj-b"], pools: ["pool:a100"], pool_member: true}), "#/pool");
    has(partUsr, "pseg-free"); has(partUsr, "pseg-drain"); has(partUsr, "排空空卡 <b class=\"num\">4</b> 卡");
    ok(!partUsr.includes("全部 8 卡空闲"), "部分排空时普通用户卡位条绝不得写全部 8 卡空闲");
    const SOldA = structuredClone(S); delete SOldA.pool.pools[0].user_stats;
    has(page(accCtx(SOldA, ADMIN_ME), "#/pool"), "待下一轮采集刷新");
    const SOldU = structuredClone(SU); delete SOldU.pool.pools[0].my_stat; delete SOldU.pool.pools[0].user_stats; delete SOldU.pool.pools[0].idle_other_count;
    const oldUsrHtml = page(accCtx(SOldU, bobMe), "#/pool");
    has(oldUsrHtml, "数据待刷新"); has(oldUsrHtml, "待下一轮采集刷新");
  });

  t("overview", "#1153 算力池历史趋势 SVG、双视角堆叠脱敏、并发切范围防乱序、2 主卡紧凑布局与按池记忆折叠", async () => {
    const NOW = OV.generated;
    const mkSer = (range, admin) => {
      const bucket_s = range === "7d" ? 3600 : 600, n = range === "7d" ? 168 : 144;
      const start = NOW - n * bucket_s;
      const ts = Array.from({length: n}, (_, i) => start + i * bucket_s);
      const gpu = ts.map((_, i) => i === 20 ? null : +(40 + (i % 45)).toFixed(1));
      const vram_pct = ts.map((_, i) => i === 20 ? null : +(50 + (i % 35)).toFixed(1));
      const vram_used = vram_pct.map(v => v == null ? null : +(v * 3.84).toFixed(1));
      const vram_total = vram_pct.map(v => v == null ? null : 384.0);
      const cpu_pct = ts.map((_, i) => i === 20 ? null : +(30 + (i % 40)).toFixed(1));
      const cpu_used = cpu_pct.map(v => v == null ? null : +(v * 0.64).toFixed(1));
      const cpu_total = cpu_pct.map(v => v == null ? null : 64.0);
      const mem_pct = ts.map((_, i) => i === 20 ? null : +(35 + (i % 30)).toFixed(1));
      const mem_used = mem_pct.map(v => v == null ? null : +(v * 2.56).toFixed(1));
      const mem_total = mem_pct.map(v => v == null ? null : 256.0);
      const hosts_n = ts.map((_, i) => i === 20 ? 0 : 2);
      const usage = admin
        ? {scope: "admin", members: [
            {key: "alice", label: "Alice", gpu_h: range === "7d" ? 120.5 : 18.4, cpu_h: 64.0, gpu: ts.map(() => 2.5), cpu: ts.map(() => 10.0)},
            {key: "bob", label: "Bob", gpu_h: range === "7d" ? 60.2 : 9.2, cpu_h: 32.0, gpu: ts.map(() => 0.5), cpu: ts.map(() => 5.0)},
            ...(range === "24h" ? [{key: "carol", label: "Carol", gpu_h: 1.5, cpu_h: 0, gpu: ts.map(() => 0.3), cpu: ts.map(() => 0)}] : []),
          ]}
        : {scope: "user",
            mine: {gpu_h: range === "7d" ? 60.2 : 9.2, cpu_h: 32.0, gpu: ts.map(() => 0.5), cpu: ts.map(() => 5.0)},
            others: {gpu_h: range === "7d" ? 120.5 : 18.4, cpu_h: 64.0, gpu: ts.map(() => 2.5), cpu: ts.map(() => 10.0)},
          };
      return {
        id: "shared", range, generated: NOW, start, end: NOW, bucket_s, ts, hosts_total: 2, covered_buckets: n - 1,
        metrics: {gpu, vram_pct, vram_used, vram_total, cpu_pct, cpu_used, cpu_total, mem_pct, mem_used, mem_total, hosts_n},
        summary: {
          gpu: {avg: 62.0, peak: 84.0, peak_ts: ts[44]},
          vram: {avg_pct: 67.0, peak_pct: 84.0, peak_used: 322.6, peak_total: 384.0, peak_ts: ts[34]},
          cpu: {avg_used: 31.5, avg_pct: 49.2, peak_used: 44.2, peak_pct: 69.0, peak_ts: ts[39]},
          mem: {avg_pct: 49.5, peak_pct: 64.0, peak_used: 163.8, peak_total: 256.0, peak_ts: ts[29]},
        },
        usage,
      };
    };

    // 1. 管理员视角：2 张主卡收敛、按需懒加载 24h、5 Tab 切换（含空桶断线与成员堆叠）、并发切 7d 防竞态、按池 localStorage 记忆折叠
    const S = structuredClone(OV);
    const A = accCtx(S, ADMIN_ME);
    const pending = [], timers = [];
    A.setTimeout = (fn, ms) => { if ((ms || 0) <= 0) timers.push(fn); return timers.length; };
    const flushTimers = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    A.fetch = (u, o) => new Promise(resolve => {
      pending.push({u, o, resolve});
    });
    const h0 = page(A, "#/pool");
    clean(h0, "#1153 管理员首屏加载态");
    const topCards = h0.match(/<div class="card\b/g) || [];
    ok(topCards.length === 2, "单池页应收敛为 2 张主卡（工作区 + 公平份额与调度表），实际 " + topCards.length);
    has(h0, "公平份额与调度表");
    has(h0, 'class="pool-ws-grid"');
    const tabOrder0 = [...h0.matchAll(/data-ph-tab="([^"]+)"/g)].map(m => m[1]);
    ok(tabOrder0.join(",") === "usage,gpu,vram,cpu,mem",
      "#1167 历史趋势 Tab 顺序应为 usage,gpu,vram,cpu,mem，实际：" + tabOrder0.join(","));
    has(h0, 'class="ph-tab on" role="tab" aria-selected="true" data-ph-tab="usage"', "#1167 成员占用应默认选中");
    has(h0, ">成员占用</button>");
    ok(!h0.includes('class="ph-sub"'), "#1167 不得再渲染独立占高的 .ph-sub 副栏");
    has(h0, 'class="ph-u-ctrl"'); has(h0, 'data-help="pool_hist_usage"');
    has(h0, 'data-ph-range="24h"'); has(h0, 'data-ph-range="7d"'); has(h0, 'data-ph-range="30d"');
    await flushTimers();
    ok(pending.length === 1 && pending[0].u === "api/pool/shared/series.json?range=24h",
      "进入算力池页应按需懒加载 24h 曲线，实际：" + pending.map(x => x.u).join(","));
    // 并发切到 7d，随后故意让更早的 24h 请求后回包，验证不串乱覆盖
    run(A, 'poolHistAct("range", "shared", "7d")');
    await flushTimers();
    ok(pending.length === 2 && pending[1].u === "api/pool/shared/series.json?range=7d",
      "切换 7 天应发 7d 请求，实际：" + pending.map(x => x.u).join(","));
    const mkResp = (body, etag) => ({
      ok: true, status: 200,
      headers: {get: k => k.toLowerCase() === "etag" ? etag : null},
      json: async () => body,
    });
    pending[1].resolve(mkResp(mkSer("7d", true), '"e-7d"'));
    await flushTimers();
    // 默认已在 usage（成员占用）Tab：校验 7d 堆叠视图、无 .ph-sub、点击图例独看单人、切换与恢复
    const hAdmUse = el(A, "view").innerHTML;
    clean(hAdmUse, "#1167 管理员 7d 成员占用默认堆叠图");
    has(hAdmUse, 'class="ph-svg"');
    has(hAdmUse, 'class="ph-grid"'); has(hAdmUse, 'class="ph-yaxis"'); has(hAdmUse, 'class="ph-xaxis"');
    has(hAdmUse, 'class="ph-foot ph-foot-usage sm"');
    ok(!hAdmUse.includes('class="ph-sub"'), "#1167 成员占用页不得出现 .ph-sub 副栏");
    has(hAdmUse, "Alice"); has(hAdmUse, "120.5"); has(hAdmUse, "卡·时");
    has(hAdmUse, 'class="ph-leg-btn" aria-pressed="false" data-ph-focus="bob"');
    has(hAdmUse, ">占卡</button>"); has(hAdmUse, ">占核</button>");
    const svgUse = (hAdmUse.match(/<svg class="ph-svg"[\s\S]*?<\/svg>/) || [""])[0];
    ok(svgUse && !svgUse.includes("<text") && !svgUse.includes("<circle"), "堆叠图 SVG 内不得含 <text> 或 <circle> 防拉伸变形");
    const tipAdmUse = run(A, 'PHKG["ph:shared:7d:usage:gpu"].at(5)');
    has(tipAdmUse, "Alice：2.5 卡"); has(tipAdmUse, "Bob：0.5 卡");
    // 点击 Bob 图例按钮：独看 Bob 独立曲线，纵轴自适应 0.6卡（不压扁到全员 4卡），支持 .ph-dot 读数
    const mkLegBtn = (focusKey) => ({
      dataset: {pid: "shared", phFocus: focusKey},
      closest(s) { return s === "[data-ph-focus]" ? this : null; },
    });
    fire(A, "click", mkLegBtn("bob"));
    const hBobFoc = el(A, "view").innerHTML;
    clean(hBobFoc, "#1167 管理员聚焦 Bob 独立曲线");
    has(hBobFoc, 'class="ph-leg-btn on" aria-pressed="true" data-ph-focus="bob"');
    has(hBobFoc, 'class="ph-leg-btn dim" aria-pressed="false" data-ph-focus="alice"');
    has(hBobFoc, 'class="ph-leg-all" data-ph-focus=""');
    const yAxisBob = (hBobFoc.match(/<div class="ph-yaxis"[^>]*>([\s\S]*?)<\/div>/) || [""])[1] || "";
    has(yAxisBob, "0.6卡</span>", "聚焦低用量成员 Bob（0.5卡）时纵轴应自适应 0.6卡而非压在全员 4卡底部");
    const svgBob = (hBobFoc.match(/<svg class="ph-svg"[\s\S]*?<\/svg>/) || [""])[0];
    ok(svgBob && !svgBob.includes("<text") && !svgBob.includes("<circle"), "聚焦单人 SVG 内不得含 <text> 或 <circle>");
    has(hBobFoc, 'class="ph-dot"', "聚焦单人曲线应复用 .ph-dot HTML 百分比圆点");
    ok(typeof run(A, 'PHKG["ph:shared:7d:usage:gpu:bob"].yPct(5)') === "number", "聚焦单人 PHKG 应返回数值 yPct 供 .ph-dot 定位");
    const tipBobFoc = run(A, 'PHKG["ph:shared:7d:usage:gpu:bob"].at(5)');
    has(tipBobFoc, "Bob 等效占卡：0.5 卡"); has(tipBobFoc, "近 7 天累计：60.2 卡·时");
    // 直接点击淡显的 Alice 图例可切换聚焦到 Alice；切 占核 口径时保留聚焦态
    fire(A, "click", mkLegBtn("alice"));
    ok(run(A, 'poolHistState("shared").focus === "alice"'), "点击淡显成员应直接切换聚焦目标");
    run(A, 'poolHistAct("metric", "shared", "cpu")');
    ok(run(A, 'poolHistState("shared").focus === "alice"'), "切换占卡/占核应保留当前聚焦成员");
    const hAdmCpuFoc = el(A, "view").innerHTML;
    has(hAdmCpuFoc, "64.0"); has(hAdmCpuFoc, "核·时");
    has(run(A, 'PHKG["ph:shared:7d:usage:cpu:alice"].at(5)'), "Alice 等效占核：10.0 核");
    // 再次点击已选中的 Alice 恢复全员堆叠视图；再聚焦后点「全部」同样恢复
    fire(A, "click", mkLegBtn("alice"));
    ok(run(A, 'poolHistState("shared").focus === null'), "再次点击已聚焦成员应恢复全员堆叠视图");
    ok(!el(A, "view").innerHTML.includes('class="ph-leg-all"'), "全员堆叠视图下不显示全部清除按钮");
    fire(A, "click", mkLegBtn("alice"));
    has(el(A, "view").innerHTML, 'class="ph-leg-all"');
    fire(A, "click", mkLegBtn(""));
    ok(run(A, 'poolHistState("shared").focus === null'), "点击全部按钮应立即恢复全员堆叠视图");
    run(A, 'poolHistAct("metric", "shared", "gpu")');
    // 24h 旧请求此时回包，不得覆盖当前选中的 7d 视图；切到 24h 聚焦仅在 24h 有数据的 Carol，再切回 7d 自动回退全员视图
    pending[0].resolve(mkResp(mkSer("24h", true), '"e-24h"'));
    await flushTimers();
    has(el(A, "view").innerHTML, "120.5", "滞后的 24h 回包绝不能覆盖当前 7d 视图");
    run(A, 'poolHistAct("range", "shared", "24h")');
    fire(A, "click", mkLegBtn("carol"));
    ok(run(A, 'poolHistState("shared").focus === "carol"'), "24h 下应可聚焦 Carol");
    run(A, 'poolHistAct("range", "shared", "7d")');
    ok(run(A, 'poolHistState("shared").focus === null'), "切换到该成员无数据的 7d 窗口时应自动回退全员视图");
    // 切到 GPU / 显存 / CPU / 内存 4 维曲线：空桶断线、覆盖率文案、无 .ph-sub、统一 .ph-foot
    run(A, 'poolHistAct("tab", "shared", "gpu")');
    const h7d = el(A, "view").innerHTML;
    clean(h7d, "#1153 管理员 7d GPU 曲线");
    const svg7d = (h7d.match(/<svg class="ph-svg"[\s\S]*?<\/svg>/) || [""])[0];
    ok(svg7d && !svg7d.includes("<text") && !svg7d.includes("<circle"), "折线图 preserveAspectRatio=none SVG 内不得含 <text> 或 <circle> 防拉伸变形");
    has(svg7d, 'vector-effect="non-scaling-stroke"', "折线图 SVG 描边应启用 non-scaling-stroke");
    has(h7d, "每小时记录 · 数据覆盖 99%（缺 1 个时段）", "7d 视图有缺失时段时应以人话显示频率与覆盖率");
    ok(!h7d.includes("桶"), "面向用户的历史图文案绝不得出现内部术语「桶」");
    ok(!h7d.includes('class="ph-sub"'), "GPU Tab 不得含 .ph-sub");
    has(h7d, 'class="ph-foot sm mut"');
    const linePaths = h7d.match(/<path d="M[^"]+" fill="none" stroke="var\(--accent\)"/g) || [];
    ok(linePaths.length === 2, "存在 1 个空桶时折线必须断开为 2 段，实际 " + linePaths.length);
    for (const [tab, expectTxt] of [["vram", "322.6/384.0G"], ["cpu", "31.5"], ["mem", "163.8/256.0G"]]) {
      run(A, `poolHistAct("tab", "shared", "${tab}")`);
      const ht = el(A, "view").innerHTML;
      clean(ht, `#1153 Tab ${tab}`);
      has(ht, expectTxt);
      ok(!ht.includes('class="ph-sub"'), `Tab ${tab} 不得含 .ph-sub`);
      has(ht, 'class="ph-foot sm mut"', `Tab ${tab} 应保留统一 .ph-foot 结构`);
    }
    // 按池记忆机架明细折叠状态（localStorage）
    run(A, 'poolRacksSetOpen("shared", true); render(false)');
    has(el(A, "view").innerHTML, 'data-pfold="racks:shared" open', "展开机架明细后应按池记住状态");
    run(A, 'poolRacksSetOpen("shared", false); render(false)');
    ok(!el(A, "view").innerHTML.includes('data-pfold="racks:shared" open'), "收起机架明细后应持久化回默认折叠");

    // 2. 普通用户视角（#1187）：兼容旧无 members 快照（他人合计），同时验证新版 usage.members 同池实名堆叠绝不与 others 双算且余量归「其他/已退池」
    const SU = structuredClone(OV);
    delete SU.proj_meta;
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    delete SU.pool.pools[0].members;
    delete SU.pool.pools[0].shares;
    delete SU.pool.pools[0].member_weights;
    SU._pool_series = {shared: {"24h": mkSer("24h", false)}};
    const bobMe = {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true};
    const U = accCtx(SU, bobMe);
    const hU0 = page(U, "#/pool");
    clean(hU0, "#1167/#1187 普通用户算力池页默认成员占用");
    ok(!hU0.includes('class="ent-sw-bar"'), "单池时不应渲染顶部单选切换条");
    const uTabOrder = [...hU0.matchAll(/data-ph-tab="([^"]+)"/g)].map(m => m[1]);
    ok(uTabOrder.join(",") === "usage,gpu,vram,cpu,mem", "普通用户 Tab 顺序应为 usage 首位");
    has(hU0, 'class="ph-tab on" role="tab" aria-selected="true" data-ph-tab="usage"');
    has(hU0, ">成员占用</button>");
    ok(!hU0.includes('class="ph-sub"'), "普通用户不应含独立 .ph-sub 副栏");
    has(hU0, "我的占用"); has(hU0, "他人合计"); has(hU0, "ph-hatch-");
    const tipUUse = run(U, 'PHKG["ph:shared:24h:usage:gpu"].at(5)');
    has(tipUUse, "我的占用：0.5 卡"); has(tipUUse, "他人合计：2.5 卡");
    // 普通用户点击「我的占用」独看 -> 再切「他人合计」 -> 再次点击恢复
    fire(U, "click", mkLegBtn("mine"));
    const hUMine = el(U, "view").innerHTML;
    clean(hUMine, "#1167 普通用户聚焦我的占用");
    has(hUMine, 'class="ph-leg-btn on" aria-pressed="true" data-ph-focus="mine"');
    has(hUMine, 'class="ph-leg-btn dim" aria-pressed="false" data-ph-focus="others"');
    has(hUMine, 'class="ph-dot"');
    const tipUMine = run(U, 'PHKG["ph:shared:24h:usage:gpu:mine"].at(5)');
    has(tipUMine, "我的占用 等效占卡：0.5 卡"); has(tipUMine, "近 24 小时累计：9.2 卡·时");
    fire(U, "click", mkLegBtn("others"));
    const hUOth = el(U, "view").innerHTML;
    has(hUOth, 'class="ph-leg-btn on" aria-pressed="true" data-ph-focus="others"');
    const tipUOth = run(U, 'PHKG["ph:shared:24h:usage:gpu:others"].at(5)');
    has(tipUOth, "他人合计 等效占卡：2.5 卡");
    fire(U, "click", mkLegBtn("others"));
    ok(run(U, 'poolHistState("shared").focus === null'), "普通用户再点他人合计应恢复堆叠视图");
    // 2b. 新版 #1187 usage.members 同池实名历史曲线：others 包含 members + 已退池余量，严禁双算
    const serMemExact = mkSer("24h", false);
    serMemExact.usage.members = [
      {label: "Bob", gpu_h: 18.4, cpu_h: 64.0, gpu: serMemExact.ts.map(() => 2.5), cpu: serMemExact.ts.map(() => 10.0)},
    ];
    const SUExact = structuredClone(SU);
    SUExact._pool_series = {shared: {"24h": serMemExact}};
    const UExact = accCtx(SUExact, bobMe);
    const hUExact = page(UExact, "#/pool");
    clean(hUExact, "#1187 普通用户实名历史曲线（无余量）");
    has(hUExact, "我的占用"); has(hUExact, "Bob");
    ok(!hUExact.includes("他人合计") && !hUExact.includes("其他/已退池"), "others 等于 members 之和时不得渲染多余的他人合计或已退池分片");
    const tipExact = run(UExact, 'PHKG["ph:shared:24h:usage:gpu"].at(5)');
    has(tipExact, "合计 3.0 卡", "mine(0.5) + Bob(2.5) = 3.0 卡，严禁把 others(2.5) 重复相加为 5.5 卡：" + tipExact);
    has(tipExact, "Bob：2.5 卡");
    fire(UExact, "click", mkLegBtn("m:0"));
    const tipSoloBob = run(UExact, 'PHKG["ph:shared:24h:usage:gpu:m:0"].at(5)');
    has(tipSoloBob, "Bob 等效占卡：2.5 卡"); has(tipSoloBob, "近 24 小时累计：18.4 卡·时");
    // 2c. others > sum(members)：差额单独展示为「其他/已退池」斜纹段，总和仍精确等于 mine + others
    const serMemRest = mkSer("24h", false);
    serMemRest.usage.members = [
      {label: "Bob", gpu_h: 11.0, cpu_h: 32.0, gpu: serMemRest.ts.map(() => 1.5), cpu: serMemRest.ts.map(() => 5.0)},
    ];
    const SURest = structuredClone(SU);
    SURest._pool_series = {shared: {"24h": serMemRest}};
    const URest = accCtx(SURest, bobMe);
    const hURest = page(URest, "#/pool");
    clean(hURest, "#1187 普通用户实名历史曲线（含已退池余量）");
    has(hURest, "Bob"); has(hURest, "其他/已退池");
    const tipRest = run(URest, 'PHKG["ph:shared:24h:usage:gpu"].at(5)');
    has(tipRest, "合计 3.0 卡", "mine(0.5) + Bob(1.5) + 余量(1.0) = 3.0 卡，严禁双算：" + tipRest);
    has(tipRest, "Bob：1.5 卡"); has(tipRest, "其他/已退池：1.0 卡");
    // 离开算力池路由应自动复位聚焦态
    fire(U, "click", mkLegBtn("mine"));
    ok(run(U, 'poolHistState("shared").focus === "mine"'));
    page(U, "#/");
    ok(run(U, 'poolHistState("shared").focus === null'), "离开算力池页切路由应自动复位聚焦成员态");
    // 多池顶部单选切换条与单选单显
    const SM = structuredClone(SU);
    SM.pool.pools.push({...structuredClone(SU.pool.pools[0]), id: "pool2", host_id: "pool:pool2", label: "第二池"});
    const hMulti = page(accCtx(SM, bobMe), "#/pool");
    has(hMulti, 'class="ent-sw-bar sm num"'); has(hMulti, "共 2 个算力池");
    has(hMulti, 'href="#/pool/public/shared"'); has(hMulti, 'href="#/pool/public/pool2"');
    has(hMulti, 'id="board-shared"'); ok(!hMulti.includes('id="board-pool2"'), "多池页面仅渲染当前选中池");
  });

  t("overview", "#1153 审计回归：部分缺配额切核数、峰值口径分离、刷新失败重试、跨代 304 补拉、尾桶截止与触屏点读", async () => {
    const NOW = 1795200300; // 尾桶仅过 300 秒（半桶）
    const ts2 = [1795199400, 1795200000];
    const mkPartialCpuSer = () => ({
      id: "shared", range: "24h", generated: NOW, start: ts2[0], end: NOW, bucket_s: 600, ts: ts2,
      hosts_total: 2, covered_buckets: 2,
      metrics: {
        gpu: [40.0, 60.0],
        vram_pct: [50.0, 60.0], vram_used: [40.0, 48.0], vram_total: [80.0, 80.0],
        cpu_used: [4.0, 10.0], cpu_total: [4.0, null], cpu_pct: [100.0, null],
        mem_pct: [30.0, 40.0], mem_used: [30.0, 40.0], mem_total: [100.0, 100.0],
        hosts_n: [1, 2],
      },
      summary: {
        gpu: {avg: 50.0, peak: 60.0, peak_ts: ts2[1]},
        vram: {avg_pct: 55.0, peak_pct: 60.0, peak_used: 48.0, peak_total: 80.0, peak_ts: ts2[1]},
        cpu: {avg_used: 7.0, avg_pct: 100.0, peak_used: 10.0, peak_used_ts: ts2[1], peak_pct: 100.0, peak_pct_ts: ts2[0], peak_pct_used: 4.0, peak_ts: ts2[0]},
        mem: {avg_pct: 35.0, peak_pct: 40.0, peak_used: 40.0, peak_total: 100.0, peak_ts: ts2[1]},
      },
      usage: {scope: "admin", members: []},
    });
    const S = structuredClone(OV);
    S.generated = NOW;
    const A = accCtx(S, ADMIN_ME);
    const pending = [], timers = [];
    A.setTimeout = (fn, ms) => { if ((ms || 0) <= 0) timers.push(fn); return timers.length; };
    const flush = async () => {
      for (let i = 0; i < 3; i++) {
        await new Promise(r => setTimeout(r, 0));
        while (timers.length) timers.shift()();
      }
    };
    A.fetch = (u, o) => new Promise((resolve, reject) => pending.push({u, o, resolve, reject}));
    page(A, "#/pool");
    await flush();
    pending[0].resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"e1"' : null}, json: async () => mkPartialCpuSer()});
    await flush();
    // P2-1 & P2-2：部分桶缺配额时，CPU 曲线切核数模式，第二桶悬停展示 10.0 核而非无实测采样，且峰值展示 10.0 核
    run(A, 'poolHistAct("tab", "shared", "cpu")');
    const hCpu = el(A, "view").innerHTML;
    const yAxisCpu = (hCpu.match(/<div class="ph-yaxis"[^>]*>([\s\S]*?)<\/div>/) || [""])[1] || "";
    has(yAxisCpu, '核</span>', "部分缺配额时 HTML Y 轴应切换为核数单位");
    has(hCpu, '峰值 <b class="num">10.0</b> 核', "核数模式峰值应取 peak_used=10.0 而非 peak_pct 对应的 4.0");
    has(hCpu, "每 10 分钟记录</span>", "完整无缺时段时应简洁显示记录频率不提缺失");
    ok(!hCpu.includes("桶"), "面向用户的历史图文案绝不得出现内部术语「桶」");
    const tipTail = run(A, 'PHKG["ph:shared:24h:cpu"].at(1)');
    has(tipTail, "10.0 核", "缺配额第二桶悬停必须显示实测 10.0 核而非空桶");
    ok(!tipTail.includes("无实测采样"), "缺配额第二桶不得被误判为无实测采样");
    // P2-4：尾桶悬停结束时刻应截断到 ser.end（NOW）而非 ts[1]+600
    has(tipTail, run(A, `tsHM(${NOW})`), "尾桶悬停结束时间应截断到 ser.end");

    // P2-6：触屏 (hover: none) 点击历史 SVG 复用 tipBind 弹出 pinTip 精确读数、准星与 HTML .ph-dot 百分比圆点
    run(A, 'matchMedia = q => ({matches: q === "(hover: none)"}); hideTip()');
    const fakeDot = {style: {left: "", top: ""}, hidden: true};
    const phSv = {
      dataset: {phg: "ph:shared:24h:cpu"},
      getBoundingClientRect: () => ({left: 0, width: 500, top: 0, height: 160}),
      querySelector: () => ({setAttribute() {}}),
      parentElement: {querySelector: sel => sel === ".ph-dot" ? fakeDot : null},
      closest(s) { return s === "svg.ph-svg" ? this : null; },
    };
    fire(A, "click", phSv, {clientX: 495, clientY: 60});
    ok(run(A, 'TIP.style.display === "block" && TIPS.pin === true && TIP.textContent.includes("10.0 核")'),
      "触屏点击历史 SVG 应弹出固定读数：" + run(A, 'TIP.textContent'));
    ok(fakeDot.hidden === false && fakeDot.style.left === "100%" && fakeDot.style.top.endsWith("%"),
      "触屏点击历史 SVG 应通过 HTML .ph-dot 百分比定位防圆点变形：" + JSON.stringify(fakeDot));

    // P2-5a：已有旧数据时刷新返回 503，保留旧图并展示 .ph-err 刷新失败条与重试按钮
    run(A, 'D.generated += 60; ensurePoolSeries("shared", "24h")');
    await flush();
    ok(pending.length === 2, "快照推进后应触发新一轮刷新");
    pending[1].resolve({ok: false, status: 503, headers: {get: () => null}, json: async () => ({error: "快照暂不可用"})});
    await flush();
    const hErr = el(A, "view").innerHTML;
    has(hErr, 'class="ph-svg"', "刷新失败时应保留旧图");
    has(hErr, 'class="ph-err sm"', "刷新失败时应展示轻错误提示条");
    has(hErr, 'data-ph-retry="1"', "刷新失败条应附带重试按钮");

    // P2-5b：请求期间 D.generated 再次推进且旧请求回 304 -> 自动清 is-busy 并补发新一代请求
    run(A, 'D.generated += 60; ensurePoolSeries("shared", "24h")');
    await flush();
    ok(pending.length === 3, "快照再次推进应发出第 3 次请求");
    run(A, 'D.generated += 60');
    pending[2].resolve({ok: true, status: 304, headers: {get: () => null}});
    await flush();
    ok(pending.length === 4, "304 返回时若 D.generated 已推进，应自动补发新一代请求，实际：" + pending.length);

    // 展开主机明细 <details data-pfold="racks:shared"> 后：toggle 持久化折叠状态，且点击内部 .prc[data-go] 正常导航不被外层 data-pfold 吞掉（PR #1165 Codex P2）
    const racksDetails = {
      dataset: {pfold: "racks:shared"}, open: true,
      matches(s) { return s === "details[data-pfold]"; },
      closest(s) { return s === "[data-pfold]" ? this : null; },
    };
    fire(A, "toggle", racksDetails);
    ok(run(A, 'poolRacksIsOpen("shared") === true'), "展开 details[data-pfold=racks:shared] 应持久化记忆");
    const hostHref = run(A, 'DH.host("srv-a")');
    const prcCard = {
      dataset: {go: hostHref},
      closest(s) {
        if (s.includes(".prc[data-go]")) return this;
        if (s === "[data-pfold]") return racksDetails;
        return null;
      },
    };
    fire(A, "click", prcCard);
    ok(run(A, "location.hash") === hostHref && run(A, "DKEY") === "host:srv-a",
      "展开主机明细后点击内部 .prc[data-go] 必须正常打开主机详情抽屉，实际：" + run(A, "location.hash") + " / " + run(A, "DKEY"));
    racksDetails.open = false;
    fire(A, "toggle", racksDetails);
    ok(run(A, 'poolRacksIsOpen("shared") === false'), "收起 details[data-pfold=racks:shared] 应持久化记忆");
    // 两页沿用旧偏好，首次点击只更新本页。
    run(A, 'ST.set("tblPoolFold", {shared: true})');
    ok(run(A, 'poolFold("hosts").shared && poolFold("home").shared'), "两页应继承旧折叠状态");
    const tblHdr = {dataset: {pfold: "tbl:shared", fscope: "hosts"}, closest(s) { return s === "[data-pfold]" ? this : null; }};
    fire(A, "click", tblHdr);
    ok(run(A, 'ST.get("hostsPoolFold", {}).shared === false && poolFold("home").shared'), "主机页展开后总览仍沿用旧折叠状态");
    page(A, "#/pool");

    // 离页清理 PHKG：直接切到项目页与切回首页均应立即清空句柄
    page(A, "#/p/proj-a");
    ok(run(A, 'Object.keys(PHKG).length === 0'), "从算力池直接切到项目页应立即清理 PHKG 句柄");
    page(A, "#/pool");
    ok(run(A, 'Object.keys(PHKG).length > 0'), "回到算力池页应重新注册 PHKG 句柄");
    page(A, "#/");
    ok(run(A, 'Object.keys(PHKG).length === 0'), "离开算力池页切回首页应清理 PHKG 句柄");
  });

  t("overview", "#1634 算力池/共享主机 24h↔7d 同步 busy、去重调度、切回保留旧数据、防风暴与静默预热", async () => {
    const T0 = OV.generated;
    const mkSer = (id, range, gen = T0) => {
      const bucket_s = range === "7d" ? 3600 : 600, n = range === "7d" ? 4 : 4;
      const start = gen - n * bucket_s;
      const ts = Array.from({length: n}, (_, i) => start + i * bucket_s);
      const vals = ts.map(() => 50.0);
      return {
        id, range, generated: gen, start, end: gen, bucket_s, ts, hosts_total: 1, covered_buckets: n,
        metrics: {gpu: vals, vram_pct: vals, vram_used: vals, vram_total: ts.map(() => 100), cpu_pct: vals, cpu_used: vals, cpu_total: ts.map(() => 100), mem_pct: vals, mem_used: vals, mem_total: ts.map(() => 100), hosts_n: ts.map(() => 1)},
        summary: {
          gpu: {avg: 50, peak: 50, peak_ts: ts[0]},
          vram: {avg_pct: 50, peak_pct: 50, peak_used: 50, peak_total: 100, peak_ts: ts[0]},
          cpu: {avg_used: 50, avg_pct: 50, peak_used: 50, peak_used_ts: ts[0], peak_pct: 50, peak_pct_ts: ts[0], peak_pct_used: 50, peak_ts: ts[0]},
          mem: {avg_pct: 50, peak_pct: 50, peak_used: 50, peak_total: 100, peak_ts: ts[0]},
        },
        usage: {scope: "admin", members: [{key: "alice", label: "Alice", gpu_h: range === "7d" ? 88.8 : 11.1, cpu_h: 4.0, gpu: ts.map(() => 1), cpu: ts.map(() => 1)}]},
      };
    };
    const mkResp = (body, etag) => ({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? etag : null}, json: async () => body});
    const mkCtx1634 = () => {
      const S = structuredClone(OV);
      S.generated = T0;
      S.pool.pools.push({...structuredClone(S.pool.pools[0]), id: "east", host_id: "pool:east", label: "东池"});
      S.hosts.push({
        id: "sh1", label: "共享sh1", worker_up: true,
        caps: {tenancy: "public", source: "hosts", link: "ssh", home: ["local", "sh1"]},
        shared_board: {id: "sh1", user_stats: [], crank_n: 0, online: true, gpus: 1, running: 0, queued: 0, free_gpus: 1, alloc_24h: 0, alloc_24h_cov: 1000, util_24h: 0, util_24h_cov: 1000},
        status: {info: {gpus: [{uuid: "G0", i: 0, name: "A100", total: 40960, used: 0}]}, running: [], waiting: []},
      });
      const A = accCtx(S, ADMIN_ME);
      const pending = [], q0 = [], qPre = [];
      let nextTid = 1;
      const canceled = new Set();
      A.setTimeout = (fn, ms) => {
        const id = nextTid++;
        if ((ms || 0) >= 800) qPre.push({id, fn, ms});
        else q0.push({id, fn, ms: ms || 0});
        return id;
      };
      A.clearTimeout = id => { canceled.add(id); };
      A.fetch = (u, o) => new Promise(resolve => pending.push({u, o, resolve}));
      const flush0 = async () => {
        for (let i = 0; i < 3; i++) {
          await new Promise(r => setTimeout(r, 0));
          while (q0.length) { const it = q0.shift(); if (!canceled.has(it.id)) it.fn(); }
        }
      };
      const flushPre = async () => {
        while (qPre.length) { const it = qPre.shift(); if (!canceled.has(it.id)) it.fn(); }
        await flush0();
      };
      return {A, pending, q0, qPre, canceled, flush0, flushPre};
    };

    // 1. 同步 busy + 去重定时器 + 静默预热 7d（800ms、不重绘 24h、点 7d 秒开）
    const {A, pending, q0, qPre, flush0, flushPre} = mkCtx1634();
    const h0 = page(A, "#/pool/public/shared");
    has(h0, "历史曲线加载中…", "首帧应同步标记 busy 并显示加载中");
    ok(!h0.includes("正在准备历史曲线…"), "首帧不得误显正在准备");
    ok(q0.length === 1, "首屏仅应排 1 次请求定时器，实际：" + q0.length);
    run(A, "render(false)");
    ok(q0.length === 1, "重复 render 不得重复排队请求定时器，实际：" + q0.length);
    await flush0();
    ok(pending.length === 1 && pending[0].u === "api/pool/shared/series.json?range=24h");
    pending[0].resolve(mkResp(mkSer("shared", "24h", T0), '"s24"'));
    await flush0();
    has(el(A, "view").innerHTML, "11.1", "24h 返回后应立即渲染");
    ok(qPre.length === 1 && qPre[0].ms === 800, "24h 完成后应以 800ms 延迟调度 7d 静默预热");
    let renders = 0;
    const origRender = A.render;
    A.render = (...args) => { renders++; return origRender(...args); };
    await flushPre();
    ok(pending.length === 2 && pending[1].u === "api/pool/shared/series.json?range=7d", "预热应拉取 7d");
    pending[1].resolve(mkResp(mkSer("shared", "7d", T0), '"s7"'));
    await flush0();
    ok(renders === 0, "静默预热 7d 返回不得触发当前 24h 视图重绘，实际：" + renders);
    has(el(A, "view").innerHTML, "11.1");
    run(A, 'poolHistAct("range", "shared", "7d")');
    ok(q0.length === 0 && pending.length === 2, "预热后点 7天 应零请求秒开");
    ok(!el(A, "view").innerHTML.includes("is-busy"), "秒开预热缓存不应带 is-busy");
    has(el(A, "view").innerHTML, "88.8");
    A.render = origRender;

    // 2. 切回已缓存范围保留旧数据 + 跨 D.generated 200 返回先渲染不风暴重拉
    run(A, 'D.generated += 120; poolHistAct("range", "shared", "24h")');
    const hBack24 = el(A, "view").innerHTML;
    has(hBack24, 'class="ph-svg-wrap is-busy"', "切回已缓存但需刷新的 24h 应保留旧图并带 is-busy");
    has(hBack24, "11.1", "切回 24h 不得清空回退白屏");
    ok(!hBack24.includes("历史曲线加载中…"), "有旧缓存时绝不回退加载空态");
    ok(q0.length === 1, "poolHistAct(range) 不得重复排两次 setTimeout，实际：" + q0.length);
    await flush0();
    ok(pending.length === 3 && pending[2].u === "api/pool/shared/series.json?range=24h");
    run(A, 'D.generated += 60');
    pending[2].resolve(mkResp(mkSer("shared", "24h", T0 + 120), '"s24-v2"'));
    await flush0();
    ok(pending.length === 3 && !el(A, "view").innerHTML.includes("is-busy"), "200 返回时差值仅 60s 应先渲染且不立即二次重拉");
    // 7d 请求飞行中 D.generated 推进 60s 后 200 返回：同样先渲染不风暴重拉
    run(A, 'D.generated += 300; poolHistAct("range", "shared", "7d")');
    has(el(A, "view").innerHTML, 'class="ph-svg-wrap is-busy"', "切回已缓存但已跨 5 分钟的 7d 应保留旧图并带 is-busy");
    has(el(A, "view").innerHTML, "88.8");
    await flush0();
    ok(pending.length === 4 && pending[3].u === "api/pool/shared/series.json?range=7d");
    run(A, 'D.generated += 60');
    pending[3].resolve(mkResp(mkSer("shared", "7d", T0 + 480), '"s7-v2"'));
    await flush0();
    ok(pending.length === 4 && !el(A, "view").innerHTML.includes("is-busy"), "7d 200 返回时差值 60s 应先渲染且不风暴重拉");

    // 3. 切到另一池时旧池回包不误重绘；页面隐藏时不预热；共享主机 #/pool/shared/sh1 返回后精确重绘
    const X = mkCtx1634();
    page(X.A, "#/pool/public/shared");
    await X.flush0();
    page(X.A, "#/pool/public/east");
    await X.flush0();
    let eastRenders = 0;
    const origEastRender = X.A.render;
    X.A.render = (...args) => { eastRenders++; return origEastRender(...args); };
    X.pending[0].resolve(mkResp(mkSer("shared", "24h", T0), '"ea"'));
    await X.flush0();
    ok(eastRenders === 0 && X.qPre.length === 0, "旧池回包不得误重绘当前东池或触发旧池预热");
    X.A.render = origEastRender;
    // document.hidden = true 时 24h 返回不调度预热
    X.A.document.hidden = true;
    X.pending[1].resolve(mkResp(mkSer("east", "24h", T0), '"eb"'));
    await X.flush0();
    ok(X.qPre.length === 0, "页面不可见时不得调度 7d 静默预热");
    X.A.document.hidden = false;
    // 共享主机路由 #/pool/shared/sh1 精确重绘
    page(X.A, "#/pool/shared/sh1");
    has(el(X.A, "view").innerHTML, "历史曲线加载中…");
    await X.flush0();
    const shIdx = X.pending.findIndex(x => x.u === "api/host/sh1/series.json?range=24h");
    ok(shIdx >= 0, "进入 #/pool/shared/sh1 应请求 host/sh1/series.json?range=24h");
    X.pending[shIdx].resolve(mkResp(mkSer("host:sh1", "24h", T0), '"sh24"'));
    await X.flush0();
    has(el(X.A, "view").innerHTML, 'class="ph-svg"', "共享主机 24h 返回后应第一时间精确重绘");
  });

  t("overview", "#1660 算力池与共享主机 30 天趋势：按需加载、跨月刻度/跨日浮层、中英双语与缓存按目标/查看者隔离", async () => {
    const endTs = 1796054400; // 2026-12-01 00:00 UTC
    const mk30d = (id, range, opts = {}) => {
      const bucket_s = range === "30d" ? 21600 : range === "7d" ? 3600 : 600;
      const n = 4;
      const start = endTs - n * bucket_s;
      const ts = Array.from({length: n}, (_, i) => start + i * bucket_s);
      const vals = ts.map(() => opts.empty ? null : 42.0);
      const gH = opts.gpuH ?? (range === "30d" ? 321.5 : range === "7d" ? 77.7 : 11.1);
      return {
        id, range, generated: endTs, start, end: endTs, bucket_s, ts, hosts_total: 1, covered_buckets: opts.empty ? 0 : n,
        metrics: {
          gpu: vals, vram_pct: vals, vram_used: vals, vram_total: ts.map(() => 100),
          cpu_pct: vals, cpu_used: vals, cpu_total: ts.map(() => 100),
          mem_pct: vals, mem_used: vals, mem_total: ts.map(() => 100), hosts_n: ts.map(() => opts.empty ? 0 : 1),
        },
        summary: opts.empty ? {gpu: {}, vram: {}, cpu: {}, mem: {}} : {
          gpu: {avg: 42, peak: 42, peak_ts: ts[2]},
          vram: {avg_pct: 42, peak_pct: 42, peak_used: 42, peak_total: 100, peak_ts: ts[2]},
          cpu: {avg_used: 42, avg_pct: 42, peak_used: 42, peak_used_ts: ts[2], peak_pct: 42, peak_pct_ts: ts[2], peak_pct_used: 42, peak_ts: ts[2]},
          mem: {avg_pct: 42, peak_pct: 42, peak_used: 42, peak_total: 100, peak_ts: ts[2]},
        },
        usage: opts.empty ? {scope: "admin", members: []} : opts.userScope
          ? {scope: "user", members: [], mine: {gpu_h: gH, cpu_h: 5.0, gpu: ts.map(() => 1), cpu: ts.map(() => 1)}, others: {gpu_h: 0, cpu_h: 0, gpu: ts.map(() => 0), cpu: ts.map(() => 0)}}
          : {scope: "admin", members: [{key: "alice", label: "Alice", gpu_h: gH, cpu_h: 12.0, gpu: ts.map(() => 1.5), cpu: ts.map(() => 2)}]},
        person_colors: {},
      };
    };
    const mkResp = (body, etag) => ({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? etag : null}, json: async () => body});
    const S = structuredClone(OV);
    S.generated = endTs;
    S.hosts.push({
      id: "sh30", label: "共享sh30", worker_up: true,
      caps: {tenancy: "public", source: "hosts", link: "ssh", home: ["local", "sh30"]},
      shared_board: {id: "sh30", user_stats: [], crank_n: 0, online: true, gpus: 1, running: 0, queued: 0, free_gpus: 1, alloc_24h: 0, alloc_24h_cov: 1000, util_24h: 0, util_24h_cov: 1000},
      status: {info: {gpus: [{uuid: "G0", i: 0, name: "A100", total: 40960, used: 0}]}, running: [], waiting: []},
    });
    const A = accCtx(S, ADMIN_ME);
    const pending = [], q0 = [], qPre = [], canceled = new Set();
    let tid = 1;
    A.setTimeout = (fn, ms) => {
      const id = tid++;
      if ((ms || 0) >= 800) qPre.push({id, fn, ms});
      else q0.push({id, fn, ms: ms || 0});
      return id;
    };
    A.clearTimeout = id => canceled.add(id);
    A.fetch = (u, o) => new Promise(resolve => pending.push({u, o, resolve}));
    const flush0 = async () => {
      for (let i = 0; i < 3; i++) {
        await new Promise(r => setTimeout(r, 0));
        while (q0.length) { const it = q0.shift(); if (!canceled.has(it.id)) it.fn(); }
      }
    };
    // 1. 算力池首屏仅拉 24h 并只调度 7d 预热，不预热 30d；切 30 天时取消待执行 7d 预热并按需发请求
    const h0 = page(A, "#/pool/public/shared");
    has(h0, 'data-ph-range="30d"');
    has(h0, ">30天</button>");
    await flush0();
    ok(pending.length === 1 && pending[0].u === "api/pool/shared/series.json?range=24h");
    pending[0].resolve(mkResp(mk30d("shared", "24h"), '"p24"'));
    await flush0();
    ok(qPre.length === 1, "24h 就绪后仅应调度 1 个 7d 预热定时器");
    run(A, 'poolHistAct("range", "shared", "30d")');
    ok(canceled.has(qPre[0].id), "切到 30天 应取消待执行的 7d 预热定时器");
    await flush0();
    ok(pending.length === 2 && pending[1].u === "api/pool/shared/series.json?range=30d", "切到 30天 应按需请求 range=30d");
    pending[1].resolve(mkResp(mk30d("shared", "30d"), '"p30"'));
    await flush0();
    const h30 = el(A, "view").innerHTML;
    clean(h30, "#1660 算力池 30d 成员占用");
    has(h30, "321.5");
    has(h30, 'data-ph-range="30d"');
    // 跨日 6 小时桶浮层须同时展示起止日期，避免只写 18:00 ~ 00:00 产生歧义（按运行环境本地午夜构造，不依赖时区）
    const midTs = run(A, 'Math.floor(new Date(2026, 11, 1, 0, 0, 0).getTime() / 1000)');
    const tipCross = run(A, `poolHistRangeTip(${midTs - 21600}, 21600, "30d", ${midTs})`);
    ok(tipCross.includes("~") && (tipCross.match(/\d{2}-\d{2}/g) || []).length === 2, "跨日 6 小时桶浮层应显示起止双日期：" + tipCross);
    const tipSolo30 = run(A, 'PHKG["ph:shared:30d:usage:gpu"].at(3)');
    has(tipSolo30, "Alice：1.5 卡");
    run(A, 'poolHistAct("focus", "shared", "alice")');
    has(run(A, 'PHKG["ph:shared:30d:usage:gpu:alice"].at(3)'), "近 30 天累计：321.5 卡·时");
    run(A, 'poolHistAct("tab", "shared", "gpu")');
    const h30Gpu = el(A, "view").innerHTML;
    has(h30Gpu, "每 6 小时记录");
    ok((h30Gpu.match(/<div class="ph-xaxis"[^>]*>([\s\S]*?)<\/div>/) || ["", ""])[1].match(/\d{2}-\d{2}/), "30d X 轴刻度应含 MM-DD 日期");

    // 2. 切到英文态验证 30d 文案零裸中文
    const oldMe = run(A, "({...ME})");
    run(A, 'ME = {...ME, lang: "en", resolved_lang: "en"}; render(false)');
    const h30En = el(A, "view").innerHTML;
    has(h30En, ">30d</button>");
    has(h30En, "6h intervals");
    run(A, 'poolHistAct("tab", "shared", "usage")');
    has(run(A, 'PHKG["ph:shared:30d:usage:gpu:alice"].at(3)'), "Past 30d total: 321.5");
    run(A, `ME = ${JSON.stringify(oldMe)}; render(false)`);

    // 3. 共享主机 #/pool/shared/sh30 同样支持 30天，且缓存键与算力池及不同查看者严格隔离
    page(A, "#/pool/shared/sh30");
    await flush0();
    const sh24 = pending.findIndex(x => x.u === "api/host/sh30/series.json?range=24h");
    ok(sh24 >= 0, "共享主机首屏应拉取 24h");
    pending[sh24].resolve(mkResp(mk30d("host:sh30", "24h", {gpuH: 22.2}), '"h24"'));
    await flush0();
    run(A, 'poolHistAct("range", "host:sh30", "30d")');
    await flush0();
    const sh30 = pending.findIndex(x => x.u === "api/host/sh30/series.json?range=30d");
    ok(sh30 >= 0, "共享主机切 30天 应请求 api/host/sh30/series.json?range=30d");
    pending[sh30].resolve(mkResp(mk30d("host:sh30", "30d", {gpuH: 444.4}), '"h30"'));
    await flush0();
    const hSh30 = el(A, "view").innerHTML;
    has(hSh30, "444.4");
    ok(!hSh30.includes("321.5"), "共享主机 30d 不得与算力池 30d 串缓存");
    // 切换查看者身份（admin:boss -> user:amy）后缓存键分离，不得复用管理员 30d 缓存
    const usrMe = {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true};
    run(A, `ME = ${JSON.stringify(usrMe)}; render(false)`);
    has(el(A, "view").innerHTML, "历史曲线加载中…", "切换查看者后不得复用上一查看者的 30d 缓存");
    await flush0();
    const sh30User = pending.filter(x => x.u === "api/host/sh30/series.json?range=30d");
    ok(sh30User.length === 2, "切换查看者后应重新请求该查看者的 30d 数据");
    sh30User[1].resolve(mkResp(mk30d("host:sh30", "30d", {gpuH: 9.9, userScope: true}), '"h30u"'));
    await flush0();
    has(el(A, "view").innerHTML, "9.9");
    ok(!el(A, "view").innerHTML.includes("444.4"), "普通成员 30d 视图不得混入管理员缓存");
    // 验证空态文案引用 30 天
    run(A, 'PSER[poolSerCacheKey("host:sh30", "30d")] = {data: ' + JSON.stringify(mk30d("host:sh30", "30d", {empty: true})) + ', gen: D.generated, busy: false, err: null, errGen: null, seq: 99, fetchedAt: Date.now()}; render(false)');
    has(el(A, "view").innerHTML, "近 30 天暂无");
  });

  ta("overview", "同物理节点合并多卡：入口显隐、预览门控、发起合并、单卡保底与英文渲染（#1508）", async () => {
    // 1. 默认快照仅有 1 台可合并机器（srv-d）：不露入口，零噪音
    const emptyCtx = accCtx(OV, ADMIN_ME);
    const scmEmpty = page(emptyCtx, "#/hosts/scm");
    ok(!scmEmpty.includes("合并多卡"), "无同节点 ≥2 台可合并机器时分组头不应出现合并多卡入口");
    const drwEmpty = run(emptyCtx, '(() => { POP = {k: "menu:srv-more", id: "srv-d"}; const s = srvDrawer("srv-d"); POP = null; return s; })()');
    ok(!drwEmpty.includes("合并多卡"), "无同节点可合并机器时单机菜单不应出现合并多卡");

    // 2. 构造同 pool-public + 同节点 s2a 的 3 台可合并机器（含 1 台在跑需确认）
    const makeMergeSnap = () => {
      const snap = structuredClone(OV);
      const fl = snap.fleet;
      fl.ops.names.merge = "合并多卡";
      fl.ops.pools["pool-public"].specs = [
        {specificationId: "s2a", specificationName: "Node-A", quantityAvailable: 1, specificationAmount: 4, isSchedule: 0, queueNum: 0},
      ];
      const baseBoot = structuredClone(fl.ops.boot["srv-d"]);
      const m1 = {...structuredClone(fl.servers.find(x => x.id === "srv-d")), id: "srv-m1", holder: "PERSON3", port: 15171, state: "keepalive", lw: null};
      const m2 = {...structuredClone(fl.servers.find(x => x.id === "srv-d")), id: "srv-m2", holder: "PERSON5", port: 15172, state: "job", lw: null};
      fl.servers.push(m1, m2);
      fl.ops.boot["srv-m1"] = {...structuredClone(baseBoot), holder: "PERSON3", job: "PERSON3", spec: "s2a", ports: {"22": "15171"}, has_clone: true};
      fl.ops.boot["srv-m2"] = {...structuredClone(baseBoot), holder: "PERSON5", job: "PERSON5", spec: "s2a", ports: {"22": "15172"}, has_clone: true};
      return snap;
    };

    const snap = makeMergeSnap();
    const pub = accCtx(snap, {...ADMIN_ME, entry: "public", ops: false});
    ok(!page(pub, "#/hosts/scm").includes("合并多卡"), "无平台操作权限时不应露出合并多卡入口");
    const pubDrw = run(pub, '(() => { POP = {k: "menu:srv-more", id: "srv-m1"}; const s = srvDrawer("srv-m1"); POP = null; return s; })()');
    ok(!pubDrw.includes("合并多卡"), "无平台操作权限时单机菜单不应露出合并多卡");

    const calls = [];
    let blockedMode = false;
    const mkPreview = req => {
      const ids = req.ids || [];
      const ack = new Set(req.ack || []);
      const needAck = ids.filter(i => i === "srv-m2");
      const unacked = needAck.filter(i => !ack.has(i));
      const sources = ids.map(id => ({
        id, holder: id === "srv-m2" ? "PERSON5" : "PERSON3", label: id, job: id, port: 15170, mine: false, gpus: 1,
        state: id === "srv-m2" ? "job" : "keepalive", work: "", lw: null,
        blocked: blockedMode && id === "srv-m2",
        need_ack: !blockedMode && id === "srv-m2",
        acked: !blockedMode && (id !== "srv-m2" || ack.has(id)),
        risk: id === "srv-m2" ? (blockedMode ? "worker running: pause queue first" : "running job will be stopped") : null,
      }));
      const items = [
        {code: "scope", item: "合并范围", ok: true, note: `${ids.length} -> ${ids.length} GPUs`},
        {code: "port", item: "端口", ok: true, note: "15171"},
        {code: "quota", item: "配额", ok: true, note: "+0"},
        {code: "spec", item: "规格", ok: true, note: "Node-A"},
      ];
      if (blockedMode) items.push({code: "ack", item: "运行态确认", ok: false, note: "srv-m2 blocked"});
      else if (unacked.length) items.push({code: "ack", item: "运行态确认", ok: false, note: "srv-m2 ack needed"});
      return {
        ok: true, ids, pool: "pool-public", private: false, spec: "s2a", spec_name: "Node-A", spec_max_gpus: 4,
        gpus: ids.length, holder: req.person || "PERSON3", person: req.person || "PERSON3", job: req.person || "PERSON3",
        to_me: false, mine: false, port: 15171, port_why: "keep", nodes: ["root@192.0.2.9"],
        image: "reg/img:v1", image_src: "cfg", run_cmd: "sleep infinity", fallback_single: !!req.fallback_single, fallback_grab: req.fallback_grab !== false,
        sources, need_ack_ids: blockedMode ? [] : needAck, unacked_ids: blockedMode ? [] : unacked,
        need_ack: !blockedMode && !!needAck.length, items, warnings: ["Concurrent stop"], can_merge: !blockedMode && !unacked.length,
        block_reason: blockedMode ? "worker running" : (unacked.length ? "need ack" : null),
        after: "1 merged host retained", checked_at: snap.generated,
      };
    };
    const fetch = async (url, opts) => {
      const body = opts?.body ? JSON.parse(opts.body) : {};
      calls.push([url, body]);
      if (url === "fleet/merge/preview") return {ok: true, status: 200, json: async () => mkPreview(body)};
      if (url === "fleet/op/merge") {
        return {
          ok: true, status: 200,
          json: async () => ({
            t: snap.generated + 10,
            op: {
              kind: "merge", active: true, ids: body.ids, person: body.person || "PERSON3", gpus: body.ids.length,
              t0: snap.generated + 10,
              steps: [
                {name: "登录", state: "ok"}, {name: "探测并核对", state: "ok"},
                {name: "并发停止旧作业", state: "run"}, {name: "提交合并作业", state: "wait"}, {name: "等 ssh、开保活", state: "wait"},
              ],
            },
          }),
        };
      }
      return {ok: true, status: 200, json: async () => ({})};
    };
    const C = mkCtx(ovSrc, snap, {filename: "overview.js", me: ADMIN_ME, live: true, fetch});
    C.RR = RR;
    C.setTimeout = (fn, ms) => { if (!ms || ms <= 0) Promise.resolve().then(fn); return 0; };
    const scm = page(C, "#/hosts/scm");
    clean(scm, "合并多卡入口页");
    has(scm, 'data-drw="#/hosts/scm/merge/pool%3Apool-public"', "分组头露出合并多卡入口");
    has(scm, 'data-drw="#/hosts/scm/renew"', "顶栏仍保留续租按钮");
    const drwM1 = run(C, '(() => { POP = {k: "menu:srv-more", id: "srv-m1"}; const s = srvDrawer("srv-m1"); POP = null; return s; })()');
    has(drwM1, 'data-drw="#/hosts/scm/merge/srv%3Asrv-m1"', "符合条件的单机抽屉菜单露出合并多卡");

    // 3. 打开独立抽屉，验证无原生 select、预览门控与风险勾选
    page(C, "#/hosts/scm/merge/srv%3Asrv-m1");
    await new Promise(r => setTimeout(r, 20));
    let html = el(C, "drwp").innerHTML;
    clean(html, "合并多卡抽屉");
    ok(!html.includes("<select"), "合并多卡抽屉不得使用原生 <select>");
    has(html, 'data-fmenu="merge:person"', "持有人选择应复用 filterMenu");
    has(html, 'data-mfb checked', "默认开启单卡保底");
    has(html, 'data-mfg checked', "默认开启全丢自动抢卡");
    has(html, 'data-fop="mergego" disabled', "未勾风险确认前开始合并按钮应禁用");
    ok(calls.some(c => c[0] === "fleet/merge/preview" && c[1].fallback_grab === true), "打开抽屉应自动调用预览接口并默认携带 fallback_grab=true");

    // 切换自动抢卡开关应同步触发预览并携带 fallback_grab
    run(C, 'mergeInput({checked: false}, {mfg: ""});');
    await new Promise(r => setTimeout(r, 20));
    ok(calls.some(c => c[0] === "fleet/merge/preview" && c[1].fallback_grab === false), "关闭自动抢卡应触发预览并携带 fallback_grab=false");
    run(C, 'mergeInput({checked: true}, {mfg: ""});');
    await new Promise(r => setTimeout(r, 20));

    // 勾选 srv-d（如有本地盘风险）与 srv-m2 风险确认后才放行
    run(C, 'mergeInput({checked: true}, {mack: "srv-d"}); mergeInput({checked: true}, {mack: "srv-m2"});');
    await new Promise(r => setTimeout(r, 20));
    html = el(C, "drwp").innerHTML;
    ok(!html.includes('data-fop="mergego" disabled'), "全部风险确认后应启用开始合并按钮");

    // 4. blocked=true 时即使勾选 ack 也禁用
    blockedMode = true;
    await run(C, 'mergePreview()');
    html = el(C, "drwp").innerHTML;
    has(html, 'data-fop="mergego" disabled', "sources[].blocked=true 时必须禁用提交");
    blockedMode = false;

    // 5. 超规格上限禁用提示
    run(C, 'D.fleet.ops.pools["pool-public"].specs[0].specificationAmount = 2; render(false)');
    has(el(C, "drwp").innerHTML, "已超规格上限（3 / 2 张）", "超出单节点上限应显示红字提示");
    has(el(C, "drwp").innerHTML, 'data-fop="mergego" disabled', "超上限应禁用提交");
    run(C, 'D.fleet.ops.pools["pool-public"].specs[0].specificationAmount = 4;');

    // 6. 选定持有人并点击发起合并
    run(C, 'mergeMenuSelect("merge:person", "PERSON3")');
    await new Promise(r => setTimeout(r, 20));
    await run(C, 'fopAct("mergego")');
    const goCall = calls.find(c => c[0] === "fleet/op/merge");
    ok(!!goCall && goCall[1].fallback_single === true && goCall[1].fallback_grab === true && goCall[1].person === "PERSON3" && goCall[1].ids.length === 3,
      "发起合并参数错误：" + JSON.stringify(goCall));
    has(el(C, "drwp").innerHTML, "并发停止旧作业", "发起后无缝复用 5 步进度条");

    // 7. 单卡保底完成态醒目提醒（中文 + 英文）
    run(C, `OPS = {t: D.generated + 20, op: {
      kind: "merge", active: false, error: null, person: "PERSON3", gpus: 3, ids: ["srv-d", "srv-m1", "srv-m2"], t0: D.generated + 10,
      steps: [{name: "登录", state: "ok"}, {name: "探测并核对", state: "ok"}, {name: "并发停止旧作业", state: "ok"}, {name: "提交合并作业", state: "ok"}, {name: "等 ssh、开保活", state: "ok"}],
      conn: {sid: "srv-new", holder: "PERSON3", cmd: "ssh -p 15171 root@192.0.2.9", gpus: 1, target_gpus: 3, mine: false, merged_from: ["srv-d", "srv-m1", "srv-m2"], fallback_single_used: true, fallback_reason: "insufficient GPUs"},
    }}; render(false);`);
    const doneZh = el(C, "drwp").innerHTML;
    clean(doneZh, "单卡保底完成态中文");
    has(doneZh, "目标 3 卡竞争被拒，已自动抢回 1 卡保底", "应醒目提示单卡保底");
    has(doneZh, "ssh -p 15171 root@192.0.2.9", "应展示保底新连接命令");
    has(doneZh, "合并自：srv-d、srv-m1、srv-m2", "应展示来源旧机列表");

    run(C, 'ME.lang = "en"; ME.resolved_lang = "en"; render(false);');
    const doneEn = el(C, "drwp").innerHTML;
    clean(doneEn, "单卡保底完成态英文");
    has(doneEn, "Merge GPUs", "英文标题");
    has(doneEn, "Target 3 GPU(s) refused; fell back to 1 GPU automatically", "英文保底提醒");
    has(doneEn, "Pre-flight checks", "英文核对标题");
    has(doneEn, "Node spec", "英文节点标题");
    has(doneEn, "Auto-queue high-priority Auto-Grab if all cards are lost", "英文自动抢卡开关");
    ok(!doneEn.includes("合并多卡") && !doneEn.includes("待合并机器") && !doneEn.includes("开始合并") && !doneEn.includes("高优抢卡"), "英文模式不应残留新增中文文案");

    // 8. 合并失败且已转入自动抢卡队列时展示补救提示与任务跳转链接（中文 + 英文）
    run(C, `ME.lang = "zh-CN"; ME.resolved_lang = "zh-CN"; OPS = {t: D.generated + 30, op: {
      kind: "merge", active: false, error: "capacity refused; grab queued", server: "Queued in Auto-Grab",
      person: "PERSON3", gpus: 3, ids: ["srv-d", "srv-m1", "srv-m2"], t0: D.generated + 20,
      fallback_single: true, fallback_grab: true, fallback_grab_task_id: "grab-1808",
      steps: [{name: "Login", state: "ok"}, {name: "Probe", state: "ok"}, {name: "Stop", state: "ok"}, {name: "Submit", state: "err"}],
    }}; render(false);`);
    const grabZh = el(C, "drwp").innerHTML;
    clean(grabZh, "合并转抢卡补救提示中文");
    has(grabZh, "已自动转入高优抢卡队列", "应显示已自动转入高优抢卡队列");
    has(grabZh, "任务 grab-1808 已排队，请勿重复手动开机。", "应提示任务编号并避免重复开机");
    has(grabZh, 'data-drw="#/hosts/scm/grab/task%3Agrab-1808"', "应提供直达自动抢卡任务抽屉链接");
    has(grabZh, "查看抢卡任务", "应显示跳转链接文案");

    run(C, 'ME.lang = "en"; ME.resolved_lang = "en"; render(false);');
    const grabEn = el(C, "drwp").innerHTML;
    clean(grabEn, "合并转抢卡补救提示英文");
    has(grabEn, "Queued in high-priority Auto-Grab", "英文补救横幅");
    has(grabEn, "Task grab-1808 is queued; do not launch manually.", "英文任务提示");
    has(grabEn, 'data-drw="#/hosts/scm/grab/task%3Agrab-1808"', "英文直达链接");
    has(grabEn, "View Auto-Grab task", "英文跳转按钮");
    ok(!/[\u4e00-\u9fff]/.test(grabEn.slice(grabEn.indexOf("Queued in high-priority Auto-Grab"), grabEn.indexOf("View Auto-Grab task") + 20)), "英文补救提示区域不应含任何汉字");
  });

  ta("overview", "合并多卡节点分组键不含 NUL 且在 HTML 属性编码往返后可准确切换（#1524）", async () => {
    const unescAttr = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&").replace(/\0/g, "\uFFFD");
    const makeMultiGroupSnap = count => {
      const snap = structuredClone(OV);
      const fl = snap.fleet;
      fl.ops.names.merge = "合并多卡";
      const poolSpecs = [];
      const baseBoot = structuredClone(fl.ops.boot["srv-d"]);
      const baseSrv = structuredClone(fl.servers.find(x => x.id === "srv-d"));
      for (let i = 0; i < count; i++) {
        const sp = `sp-"${i}:a`;
        poolSpecs.push({specificationId: sp, specificationName: `Node-${i}`, quantityAvailable: 1, specificationAmount: 4, isSchedule: 0, queueNum: 0});
        for (let j = 0; j < 2; j++) {
          const id = `srv-g${i}-${j}`;
          fl.servers.push({...structuredClone(baseSrv), id, holder: j ? "PERSON5" : "PERSON3", port: 15170 + i * 10 + j, state: "keepalive", lw: null});
          fl.ops.boot[id] = {...structuredClone(baseBoot), holder: j ? "PERSON5" : "PERSON3", job: j ? "PERSON5" : "PERSON3", spec: sp, ports: {"22": String(15170 + i * 10 + j)}, has_clone: true};
        }
      }
      fl.ops.pools["pool-public"].specs = poolSpecs;
      return snap;
    };

    // 2 组：分段胶囊 data-mgrp 属性往返切换
    const C2 = mkCtx(ovSrc, makeMultiGroupSnap(2), {filename: "overview.js", me: ADMIN_ME, live: false});
    C2.RR = RR;
    page(C2, "#/hosts/scm/merge/pool%3Apool-public");
    const h2 = el(C2, "drwp").innerHTML;
    const mgrpVals = [...h2.matchAll(/data-mgrp="([^"]*)"/g)].map(m => unescAttr(m[1]));
    ok(mgrpVals.length === 2, "2 组应渲染 2 个切换胶囊：" + JSON.stringify(mgrpVals));
    ok(mgrpVals.every(v => !v.includes("\0") && !v.includes("\uFFFD")), "mergeGroupKey 不得包含 NUL 或替换符：" + JSON.stringify(mgrpVals));
    const target2 = mgrpVals[1];
    C2.targetKey = target2;
    run(C2, "mergeSelectGroupKey(targetKey)");
    ok(run(C2, "MPICK.pool") === "pool-public" && run(C2, "MPICK.spec") === 'sp-"1:a', "点击第 2 组胶囊后应精确切到对应节点：" + run(C2, "JSON.stringify({pool: MPICK.pool, spec: MPICK.spec})"));

    // 5 组：filterMenu data-fmval 属性往返切换
    const C5 = mkCtx(ovSrc, makeMultiGroupSnap(5), {filename: "overview.js", me: ADMIN_ME, live: false});
    C5.RR = RR;
    page(C5, "#/hosts/scm/merge/pool%3Apool-public");
    run(C5, 'POP = {k: "menu:fm:merge:group", id: ""}; render(false)');
    const h5 = el(C5, "drwp").innerHTML;
    ok(!h5.includes("<select"), "多组切换不得使用原生 <select>");
    const fmVals = [...h5.matchAll(/data-fmopt="merge:group" data-fmval="([^"]*)"/g)].map(m => unescAttr(m[1]));
    ok(fmVals.length === 5, "5 组应渲染 5 个 filterMenu 选项：" + fmVals.length);
    ok(fmVals.every(v => !v.includes("\0") && !v.includes("\uFFFD")), "filterMenu 分组键不得包含 NUL 或替换符");
    C5.targetKey = fmVals[4];
    run(C5, 'mergeMenuSelect("merge:group", targetKey)');
    ok(run(C5, "MPICK.pool") === "pool-public" && run(C5, "MPICK.spec") === 'sp-"4:a', "filterMenu 选择第 5 组后应精确切到对应节点");
  });

  t("overview", "fleetops 与 fleetgrab 英文 preview 按 code / pending / reason_codes / block_code 判定", () => {
    const enMe = {...ADMIN_ME, lang: "en", resolved_lang: "en"};
    const E = mkCtx(ovSrc, OV, {hash: "#/hosts/scm", filename: "overview.js", me: enMe});
    const pvEn = {
      kind: "swap", pool: "pool-public", person: "PERSON5", job: "PERSON5", name: "PERSON5",
      spec: "s2a", orig_spec: "s2a", spec_name: "nodeA-1GPU", port: "15003",
      image: "registry.local/lab/ubuntu:base", image_src: "Saved for this person",
      run_cmd: "sleep infinity", nodes: ["root@192.0.2.9"], checked_at: OV.generated,
      specs: OV.fleet.ops.pools["pool-public"].specs,
      items: [
        {code: "job", item: "Job name", ok: true, note: "PERSON5"},
        {code: "port", item: "Port", ok: true, note: "15003 (reusing previous port)"},
        {code: "image", item: "Image", ok: null, pending: true, note: "Image not read yet; sync with platform first"},
        {code: "quota", item: "Quota", ok: true, note: "Public pool after change: 2 GPU(s)"},
        {code: "spec", item: "Spec", ok: null, note: "nodeA-1GPU: availability missing"},
      ],
    };
    const wEn = run(E, `FWIZ = {kind: "swap", sid: "srv-d", pool: "pool-public", person: "PERSON5", spec: "s2a", ack: true, newp: "", adv: false, pv: ${JSON.stringify(pvEn)}}; wizForm()`);
    has(wEn, "Port 15003 (reusing previous port)", "英文 preview 应按 code=port 取出端口说明");
    has(wEn, "Public pool after change: 2 GPU(s)", "英文 preview 应按 code=quota 取出配额说明");
    has(wEn, "Image not read yet; sync with platform first", "pending=true 应直接渲染后端说明");
    has(wEn, "Spec not verified", "pending 缺失时应回退到未核对提示");
    ok(!wEn.includes("Job name not verified"), "不应误把已通过项当未核对");
    const wNoPerson = run(E, `FWIZ = {kind: "swap", sid: "srv-d", pool: "pool-public", person: "", spec: "s2a", ack: false, newp: "", adv: false, pv: {specs: D.fleet.ops.pools["pool-public"].specs, items: [{code: "job", item: "Job name", ok: false, note: "Job name required (preview)"}]}}; wizForm()`);
    ok(!wNoPerson.includes("Job name required (preview)"), "未选人时应按 code=job 过滤作业名报错");
    const wNoSpec = run(E, `FWIZ = {kind: "move", sid: "srv-d", pool: "pool-public", person: "PERSON3", spec: null, ack: false, newp: "", adv: false, pv: {orig_spec: "s2a", specs: D.fleet.ops.pools["pool-public"].specs, items: [{code: "spec", item: "Spec", ok: false, note: "Target spec required (preview)"}]}}; wizForm()`);
    ok(!wNoSpec.includes("Target spec required (preview)"), "换节点未选规格时应按 code=spec 过滤规格报错");
    run(E, "FWIZ = null");

    const gHtml = run(E, `grabPreviewHtml({
      pv: {
        can_create: false,
        block_code: "no_template",
        block_reason: "",
        target_checks: [
          {tier: 1, pool: "pool-a", ok: false, template_ok: true, unknown_free: true, exhausted: false, quota: {ok: true}, reasons: ["Pending cleanup task g_1"], reason_codes: ["unknown_free", "pending_cleanup"]},
          {tier: 2, pool: "pool-b", ok: false, template_ok: true, unknown_free: false, exhausted: false, quota: {ok: false}, reasons: ["Quota exceeded"], reason_codes: ["quota"]},
          {tier: 3, pool: "pool-c", ok: false, template_ok: true, unknown_free: false, exhausted: false, quota: {ok: true}, reasons: ["Full now"], reason_codes: ["exhausted"]},
        ],
      },
    })`);
    has(gHtml, "No target pool has a usable launch template", "block_code=no_template 且无 block_reason 时应展示拦截提示");
    has(gHtml, "Pending cleanup task g_1", "pending_cleanup 与 unknown_free 并存时不得被误报为余量待查");
    has(gHtml, "Quota full (waiting)", "reason_codes=quota 应识别为配额满");
    has(gHtml, "Full (waiting)", "reason_codes=exhausted 应识别为满卡");
  });
}

function registerRecoverPolicy(ctx) {
  const {ok, ta, clean, has, tips, ovSrc, mkCtx, OV, J, run, ADMIN_ME, OWNER_ME, el, drw, page, accCtx} = ctx;

  ta("overview", "#1509 平台故障自动拉起 13 态进度、保底回迁跳转与独立策略抽屉（中英双语、无 select）", async () => {
    const SR = JSON.parse(JSON.stringify(J("overview_recover.json")));
    const rv = SR.fleet.ops.recover_view;
    const gv = SR.fleet.ops.grab_view;
    const calls = [];
    let nextResp = null;
    const mkFetch = () => async (u, opts) => {
      const url = String(u || "");
      const method = (opts?.method || "GET").toUpperCase();
      const body = opts?.body ? JSON.parse(opts.body) : null;
      calls.push([url, method, body]);
      if (url === "fleet/recover.json") return {ok: true, status: 200, headers: {get: () => null}, json: async () => rv};
      if (url === "fleet/grab.json") return {ok: true, status: 200, headers: {get: () => null}, json: async () => gv};
      if (url === "fleet/recover/settings" && method === "POST") {
        if (nextResp) {
          const r = nextResp;
          nextResp = null;
          return {ok: r.status < 400, status: r.status, headers: {get: () => null}, json: async () => r.body};
        }
        const cur = rv.policies[body.sid];
        const t1 = cur.targets[0];
        if (!body.enabled) {
          rv.policies[body.sid] = {enabled: false, wait_s: cur.wait_s, force_ack: false, targets: [t1]};
        } else {
          rv.policies[body.sid] = {enabled: true, wait_s: body.wait_s, force_ack: !!body.force_ack, targets: [t1, ...body.fallback_targets]};
        }
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(rv))};
      }
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({error: "unsupported"})};
    };

    const A = mkCtx(ovSrc, SR, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    // 1. 13 态映射完整覆盖（中英双语且英文无汉字残留）
    const phases = ["detecting", "paused", "preflight", "submitting", "submitted", "restoring", "uncertain", "refused", "blocked", "watching", "backoff", "succeeded", "upgrading"];
    for (const ph of phases) {
      const mZh = run(A, `recoverPhaseMeta(${JSON.stringify(ph)})`);
      ok(mZh && mZh.label && mZh.label !== ph && mZh.desc, `中文 13 态映射缺失或未翻译：${ph}`);
    }

    // 2. 3 台合成主机卡片进度展示（srv-e 侦测倒计时、srv-i 全满持续守候、srv-g 第 2 档保底已挂回迁）
    const scmHtml = page(A, "#/hosts/scm");
    clean(scmHtml, "#1509 scm 进度卡片");
    has(scmHtml, "侦测中");
    has(scmHtml, "等原池余 2 分钟");
    has(scmHtml, "15 秒后复查");
    has(scmHtml, "全满守候中");
    ok(!scmHtml.includes("/6 次") && !scmHtml.includes("候补 30 分钟"), "不得再出现旧 6 次/30 分钟候补上限文案");
    has(scmHtml, "保底已挂回迁");
    has(scmHtml, "第 2 档保底");
    has(scmHtml, "回迁任务 g_up10");
    has(scmHtml, 'href="#/hosts/scm/grab/task%3Ag_up10"');

    // 3. 主机详情抽屉：结构化进度条 + 策略配置直达按钮 + uncertain 硬熔断明确提醒
    const srvEDrw = drw(A, "#/hosts/scm/srv/srv-e");
    clean(srvEDrw, "#1509 srv-e 抽屉");
    has(srvEDrw, 'href="#/hosts/scm/recover/srv-e"');
    has(srvEDrw, "回退 2 档次要池");
    has(srvEDrw, "策略配置");
    run(A, 'D.fleet.ops.auto_recover.progress["srv-d"] = {phase: "uncertain", remaining_s: 0, next_check_at: null, tier: 1, new_sid: null, followup_task_id: null};');
    const uncHtml = drw(A, "#/hosts/scm/srv/srv-d");
    has(uncHtml, "结果未知已停用");
    has(uncHtml, "请人工只读核对，绝不重提");
    run(A, 'delete D.fleet.ops.auto_recover.progress["srv-d"];');

    // 4. 一键跳转抢卡抽屉定位回迁任务 g_up10 并展示保底回迁徽标
    const gDrw = drw(A, "#/hosts/scm/grab/task%3Ag_up10");
    clean(gDrw, "#1509 抢卡回迁定位");
    has(gDrw, 'class="grab-card focus" data-grab-id="g_up10"');
    has(gDrw, "保底回迁");

    // 5. 独立策略抽屉 #/hosts/scm/recover/srv-e：零 <select>、第 1 档固定、filterMenu 排除原池与已选池、调序、校验、保存与关闭
    const recHtml = drw(A, "#/hosts/scm/recover/srv-e");
    clean(recHtml, "#1509 srv-e 策略抽屉");
    ok(!recHtml.includes("<select"), "故障恢复策略抽屉严禁出现原生 <select>");
    has(recHtml, "第 1 档（固定）");
    has(recHtml, "pool-public");
    has(recHtml, 'class="seg"');
    ok((recHtml.match(/data-help="scm_recover"/g) || []).length === 1, "策略抽屉应仅保留 1 处 scm_recover 问号");
    has(recHtml, "原节点失联等待（秒）");
    has(recHtml, "原池满卡直接切次要池；仅原节点迟迟未恢复时，等满此时间后切次要池先顶上");
    has(recHtml, "保底机就绪后，会自动等原池或更高优先级的备选池有空卡。默认等保底机空闲再迁移。");
    has(recHtml, "允许首次迁往更优档位时强停保底机上的实验。后续迁移不继承此授权。");
    ok(!recHtml.includes("后续升级子单不继承强停授权"), "不应再暴露内部术语「后续升级子单不继承强停授权」");
    ok(!recHtml.includes("等待原池恢复阈值"), "不应再使用旧标签「等待原池恢复阈值」");
    // 打开 filterMenu 验证选项已过滤原池 pool-public 与另一档已选池 pool-backup
    run(A, 'POP = {k: "menu:fm:rec:pool:0", id: ""}; render(false);');
    const fmHtml = el(A, "drwp").innerHTML;
    ok(!fmHtml.includes("<select"), "打开 filterMenu 后仍不得出现原生 <select>");
    ok(!fmHtml.includes('data-fmopt="rec:pool:0" data-fmval="pool-public"'), "备选池菜单须自动过滤原池 pool-public");
    ok(!fmHtml.includes('data-fmopt="rec:pool:0" data-fmval="pool-backup"'), "备选池菜单须自动过滤其他档位已选池");
    run(A, "POP = null;");
    // 校验 wait_s 边界
    run(A, 'recoverInput({dataset: {recp: "wait_s"}, value: "1801"}, "input");');
    ok(run(A, 'recoverCheckDraft(RECOVER.draft).errs.length > 0'), "wait_s > 1800 须被拦截");
    run(A, 'recoverInput({dataset: {recp: "wait_s"}, value: "12.5"}, "input");');
    ok(run(A, 'recoverCheckDraft(RECOVER.draft).errs.length > 0'), "小数 wait_s 须被拦截");
    // 调序 + 改 wait_s=300 + 勾 force_ack 并保存：验证 fallback_targets = targets.slice(1)
    run(A, 'recoverAct("tier-down", {idx: "0"}); recoverAct("wait-preset", {val: "300"}); recoverInput({dataset: {recp: "force_ack"}, checked: true}, "change");');
    await run(A, 'recoverSave()');
    const saveOn = calls.filter(([u, m]) => u === "fleet/recover/settings" && m === "POST").at(-1);
    ok(saveOn && saveOn[2].sid === "srv-e" && saveOn[2].enabled === true && saveOn[2].wait_s === 300 && saveOn[2].force_ack === true, "保存请求体应包含 sid/enabled/wait_s/force_ack");
    ok(JSON.stringify(saveOn[2].fallback_targets) === JSON.stringify([{pool: "pool-backup", spec: "s3a"}, {pool: "pool-private", spec: "s1"}]), "fallback_targets 应严格等于 targets.slice(1) 且保留新顺序：" + JSON.stringify(saveOn[2].fallback_targets));
    // 备节点 409 standby: true 与普通 400 错误提示
    nextResp = {status: 409, body: {error: "standby", standby: true}};
    run(A, 'recoverAct("mode", {val: "off"});');
    await run(A, 'recoverSave()');
    has(el(A, "drwp").innerHTML, "当前为备用看板，策略只读，请到主看板修改");
    nextResp = {status: 400, body: {error: "备选池不存在"}};
    await run(A, 'recoverSave()');
    has(el(A, "drwp").innerHTML, "备选池不存在");
    // 关闭回退只发送 {sid, enabled: false}
    await run(A, 'recoverSave()');
    const saveOff = calls.filter(([u, m]) => u === "fleet/recover/settings" && m === "POST").at(-1);
    ok(JSON.stringify(saveOff[2]) === JSON.stringify({sid: "srv-e", enabled: false}), "关闭回退应仅发送 {sid, enabled: false}：" + JSON.stringify(saveOff[2]));

    // 6. 不满足跨池准入（借用机）仅支持原地拉起，禁止启用回退
    const SB = JSON.parse(JSON.stringify(J("overview_recover.json")));
    const srvD = SB.fleet.servers.find(s => s.id === "srv-d");
    srvD.borrow = {since: SB.generated - 600, until: SB.generated + 3600, for: ["proj-a"]};
    const B = mkCtx(ovSrc, SB, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    const bDrw = drw(B, "#/hosts/scm/recover/srv-d");
    has(bDrw, "借用中的服务器仅支持原地拉起");
    ok(/data-recp="mode" data-val="on"[^>]*disabled/.test(bDrw), "借用机须禁用启用次要池回退按钮");

    // 7. 英文模式：13 态 + 策略抽屉 + 回迁定位抽屉零中文泄露
    const enMe = {...ADMIN_ME, lang: "en", resolved_lang: "en"};
    const E = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_recover.json"))), {hash: "#/hosts/scm", filename: "overview.js", me: enMe, fetch: mkFetch()});
    for (const ph of phases) {
      const mEn = run(E, `recoverPhaseMeta(${JSON.stringify(ph)})`);
      ok(mEn && mEn.label && !/[\u4e00-\u9fff]/.test(mEn.label + mEn.desc), `英文 13 态含汉字或缺失：${ph}`);
    }
    const enRecDrw = drw(E, "#/hosts/scm/recover/srv-e");
    has(enRecDrw, "Auto-recover policy");
    has(enRecDrw, "Tier 1 (fixed)");
    has(enRecDrw, "Pool: ");
    has(enRecDrw, "Wait when primary node is unreachable (s)");
    has(enRecDrw, "Switches immediately if the primary pool is full; otherwise waits this long before launching a fallback.");
    has(enRecDrw, "Once the fallback host is ready, labmon watches the primary pool and higher-priority fallback pools for free GPUs. By default, it waits for the host to be idle before moving.");
    has(enRecDrw, "Allow force-stopping experiments on the fallback host for the first move to a higher-priority tier. Later moves do not inherit this permission.");
    ok(!enRecDrw.includes("child upgrades never inherit force-stop"), "英文策略抽屉不应含内部术语 child upgrades never inherit force-stop");
    ok((enRecDrw.match(/data-help="scm_recover"/g) || []).length === 1, "英文策略抽屉应仅保留 1 处 scm_recover 问号");
    ok(!enRecDrw.includes("Fallback pool: "), "英文备选池前缀应精简为 Pool: 以避免宽屏截断");
    ok(!enRecDrw.includes("<select"), "英文策略抽屉严禁出现原生 <select>");
    ok(!/[\u4e00-\u9fff]/.test(enRecDrw.replace(/<[^>]+>/g, " ")), "英文策略抽屉可见文案不应含汉字残留");
    const enScm = page(E, "#/hosts/scm");
    has(enScm, "Recheck in 15s");
    const enGrab = drw(E, "#/hosts/scm/grab/task%3Ag_up10");
    has(enGrab, "Fallback return");

    // 8. #1536 打磨与红队补漏：秒级倒计时归零态 + 同一响应时间锚点（P2-3）+ 活跃期节流刷新 + 离开清理
    const recCalls = [];
    let liveRv = JSON.parse(JSON.stringify(SR.fleet.ops.recover_view));
    const S_CD = JSON.parse(JSON.stringify(J("overview_recover.json")));
    const fakeBaseNow = S_CD.generated;
    const CD_FETCH = async (u) => {
      if (String(u || "") === "fleet/recover.json") {
        recCalls.push(u);
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(liveRv))};
      }
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({error: "unsupported"})};
    };
    const C = mkCtx(ovSrc, S_CD, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, live: true, fetch: CD_FETCH});
    // 模拟未打开策略抽屉（RECOVER.at === 0）且响应带 server_time：remaining_s 与 next_check_at 严格随同一响应时钟推进
    run(C, `
      RECOVER.data = null; RECOVER.at = 0; RECOVER.offset = 0;
      const _origNow = Date.now;
      globalThis.__t = ${fakeBaseNow * 1000};
      Date.now = () => globalThis.__t;
      D.fleet.ops.auto_recover.server_time = ${fakeBaseNow};
      D.fleet.ops.auto_recover.progress["srv-e"] = {phase: "detecting", remaining_s: 65, next_check_at: ${fakeBaseNow + 12}, tier: 1, new_sid: null, followup_task_id: null};
      render(false);
      globalThis.__t1_next = recoverNextCheckText(recoverProgressEntry("srv-e").prog, recoverProgressEntry("srv-e"));
      globalThis.__t1_rem = recoverRemainSec(recoverProgressEntry("srv-e").prog, recoverProgressEntry("srv-e"));
      globalThis.__t += 5000;
      globalThis.__t2_next = recoverNextCheckText(recoverProgressEntry("srv-e").prog, recoverProgressEntry("srv-e"));
      globalThis.__t2_rem = recoverRemainSec(recoverProgressEntry("srv-e").prog, recoverProgressEntry("srv-e"));
      globalThis.__t += 8000;
      globalThis.__t3_next = recoverNextCheckText(recoverProgressEntry("srv-e").prog, recoverProgressEntry("srv-e"));
      Date.now = _origNow;
    `);
    ok(run(C, "globalThis.__t1_next") === "12 秒后复查", "倒计时 >0 应为「12 秒后复查」，实得：" + run(C, "globalThis.__t1_next"));
    ok(run(C, "globalThis.__t1_rem") === 65, "锚点初始 remaining_s 应为 65");
    ok(run(C, "globalThis.__t2_next") === "7 秒后复查", "推进 5s 后未开抽屉也应准确递减为「7 秒后复查」，实得：" + run(C, "globalThis.__t2_next"));
    ok(run(C, "globalThis.__t2_rem") === 60, "推进 5s 后 remaining_s 应递减为 60");
    ok(run(C, "globalThis.__t3_next") === "正在复查…", "倒计时归零后应切换为「正在复查…」，实得：" + run(C, "globalThis.__t3_next"));
    // 英文归零态
    const C_EN = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_recover.json"))), {hash: "#/hosts/scm", filename: "overview.js", me: enMe, live: true, fetch: CD_FETCH});
    ok(run(C_EN, `recoverNextCheckText({next_check_at: D.generated})`) === "Rechecking…", "英文归零态应为 Rechecking…");
    ok(run(C_EN, `recoverNextCheckText({next_check_at: D.generated + 65})`) === "Recheck in 1m 5s", "英文 >60s 应为 Recheck in 1m 5s");
    // 活跃期 ticker：触发 GET /fleet/recover.json；离开 #/hosts 自动停止
    run(C, `
      globalThis.__ivs = [];
      globalThis.__cleared = [];
      globalThis.__origSI = setInterval; globalThis.__origCI = clearInterval; globalThis.__origNow = Date.now;
      let __id = 1;
      setInterval = (fn) => { const id = __id++; __ivs.push({id, fn}); return id; };
      clearInterval = (id) => { __cleared.push(id); };
      Date.now = () => ${fakeBaseNow * 1000};
      RECOVER_CLOCK = null; RECOVER.at = 0; RECOVER.loading = false; RECOVER.retryAfter = 0;
      location.hash = "#/hosts/scm";
      recoverClockSync();
      globalThis.__clockOn = !!RECOVER_CLOCK;
    `);
    ok(run(C, "globalThis.__clockOn") === true, "活跃期在 #/hosts/scm 应启动 RECOVER_CLOCK");
    await run(C, `RECOVER_CLOCK && __ivs.at(-1).fn()`);
    ok(recCalls.length >= 1, "活跃期 RECOVER_CLOCK 首次无缓存应拉取 fleet/recover.json");
    run(C, `location.hash = "#/projects"; DKEY = null; recoverClockSync(); globalThis.__clockOff = !RECOVER_CLOCK; setInterval = __origSI; clearInterval = __origCI; Date.now = __origNow;`);
    ok(run(C, "globalThis.__clockOff") === true, "离开 #/hosts 作用域后应自动清理 RECOVER_CLOCK");

    // 9. 第 1 档 32 位哈希规格 ID 映射为可读规格名（含 spec_name 兜底 & 未映射不露哈希）
    const SH = JSON.parse(JSON.stringify(J("overview_recover.json")));
    const fakeHash = "0ac62d146c801a146fb0d3cf89b20d8c";
    const unknownHash = "deadbeefdeadbeefdeadbeefdeadbeef";
    SH.fleet.ops.pools["pool-public"].specs.push({specificationId: fakeHash, specificationName: "node08-8GPUs-A6000", quantityAvailable: 1, specificationAmount: 8});
    SH.fleet.ops.recover_view.policies["srv-e"].targets[0].spec = fakeHash;
    const H = mkCtx(ovSrc, SH, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    const hDrw = drw(H, "#/hosts/scm/recover/srv-e");
    has(hDrw, "node08-8GPUs-A6000");
    ok(!hDrw.includes(fakeHash), "第 1 档不应直接暴露 32 位规格哈希");
    SH.fleet.ops.pools["pool-public"].specs.pop();
    SH.fleet.ops.pools["pool-public"].specs.push({specificationId: fakeHash, spec_name: "node09-4GPUs-L40S"});
    const H2 = mkCtx(ovSrc, SH, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    has(drw(H2, "#/hosts/scm/recover/srv-e"), "node09-4GPUs-L40S");
    SH.fleet.ops.recover_view.policies["srv-e"].targets[0].spec = unknownHash;
    const H3 = mkCtx(ovSrc, SH, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    const h3Drw = drw(H3, "#/hosts/scm/recover/srv-e");
    ok(!h3Drw.includes(unknownHash), "映射表中不存在的 32 位规格哈希也不应裸露在页面上");
    has(h3Drw, "原规格");

    // 9b. 备选档未选规格时，按钮展示短文案「自动选择」/「Auto match」，不把长括号说明塞进按钮导致截断
    const SA = JSON.parse(JSON.stringify(J("overview_recover.json")));
    SA.fleet.ops.recover_view.policies["srv-e"].targets[1].spec = "";
    const AZ = mkCtx(ovSrc, SA, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch()});
    const azDrw = drw(AZ, "#/hosts/scm/recover/srv-e");
    const azSpecBtn = (azDrw.match(/<button[^>]*id="rec-spec-0"[^>]*>[\s\S]*?<\/button>/) || [""])[0];
    has(azSpecBtn, "自动选择");
    ok(!azSpecBtn.includes("按最贴近卡数"), "中文规格按钮不得塞入长括号说明");
    const AE = mkCtx(ovSrc, JSON.parse(JSON.stringify(SA)), {hash: "#/hosts/scm", filename: "overview.js", me: enMe, fetch: mkFetch()});
    const aeDrw = drw(AE, "#/hosts/scm/recover/srv-e");
    const aeSpecBtn = (aeDrw.match(/<button[^>]*id="rec-spec-0"[^>]*>[\s\S]*?<\/button>/) || [""])[0];
    has(aeSpecBtn, "Auto match");
    ok(!aeSpecBtn.includes("closest GPU count"), "英文规格按钮不得塞入长括号说明");

    // 10. 红队 P1-7：不预注入 recover_view 时首次异步打开已启保底主机，加载期间禁止保存；返回后完整回显且 dirty=false；失败显示重试
    const SP1 = JSON.parse(JSON.stringify(J("overview_recover.json")));
    const realRv = JSON.parse(JSON.stringify(SP1.fleet.ops.recover_view));
    delete SP1.fleet.ops.recover_view;
    let resolveGet = null, failGet = false;
    const p1Calls = [];
    const p1Fetch = async (u, opts) => {
      const url = String(u || "");
      const method = (opts?.method || "GET").toUpperCase();
      p1Calls.push([url, method, opts?.body ? JSON.parse(opts.body) : null]);
      if (url === "fleet/recover/settings" && method === "POST") {
        const saved = JSON.parse(JSON.stringify(realRv));
        const {sid, wait_s} = JSON.parse(opts.body);
        saved.policies[sid].wait_s = wait_s;
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => saved};
      }
      if (url === "fleet/recover.json") {
        if (failGet) return {ok: false, status: 500, headers: {get: () => null}, json: async () => ({error: "后端暂不可用"})};
        if (resolveGet) await new Promise(res => { resolveGet = res; });
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(realRv))};
      }
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({error: "unsupported"})};
    };
    const L = mkCtx(ovSrc, SP1, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, live: true, fetch: p1Fetch});
    const loadingDrw = drw(L, "#/hosts/scm/recover/srv-e");
    has(loadingDrw, "正在读取策略…");
    ok(!run(L, "RECOVER.draft"), "GET /fleet/recover.json 未返回前不得提前构造默认关闭草稿");
    ok(/data-recp="save"[^>]*disabled/.test(loadingDrw), "策略加载完成前必须禁用保存按钮");
    await run(L, "recoverLoad(true)");
    const loadedDrw = drw(L, "#/hosts/scm/recover/srv-e");
    ok(run(L, "RECOVER.draft?.enabled === true"), "GET 返回后应回显 enabled=true");
    ok(run(L, "RECOVER.draft?.targets?.length === 3"), "GET 返回后应回显完整 3 档（含 2 档备选）");
    ok(run(L, "RECOVER.draft?.wait_s === '180' && RECOVER.draft?.force_ack === false"), "GET 返回后应回显 wait_s 与 force_ack");
    ok(run(L, "recoverIsDirty(RECOVER.draft) === false"), "刚加载真实策略后 dirty 必须为 false");
    ok(/data-recp="save"[^>]*disabled/.test(loadedDrw), "未修改时保存按钮应保持禁用");
    await run(L, "recoverSave()");
    ok(!p1Calls.some(([u, m]) => u === "fleet/recover/settings" && m === "POST"), "加载前或未修改不得误发 {enabled: false} 保存请求");
    // 轮询先发出，保存先完成，最后才收到旧策略。
    resolveGet = true;
    const pendingGet = run(L, "recoverLoad(true)");
    ok(typeof resolveGet === "function", "轮询请求应已发出");
    await run(L, "RECOVER.draft.wait_s = '300'; recoverSave()");
    ok(run(L, "RECOVER.data.policies['srv-e'].wait_s === 300"), "保存应先应用新策略");
    resolveGet();
    await pendingGet;
    ok(run(L, "RECOVER.data.policies['srv-e'].wait_s === 300"), "旧轮询不得覆盖已保存的策略");
    ok(run(L, "!RECOVER.loading && RECOVER.draft.wait_s === '300' && !recoverIsDirty(RECOVER.draft)"), "轮询结束后草稿应与新策略一致");
    // 失败场景展示明确错误与「重试」按钮
    failGet = true;
    const LF = mkCtx(ovSrc, JSON.parse(JSON.stringify(SP1)), {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, live: true, fetch: p1Fetch});
    await run(LF, "recoverLoad(true)");
    const failDrw = drw(LF, "#/hosts/scm/recover/srv-e");
    has(failDrw, "后端暂不可用");
    has(failDrw, 'data-recp="retry"');
    has(failDrw, "重试");

    // 11. 权限隔离：公网无 public_ops 管理员只读、普通用户不可打开
    const pubMe = {...ADMIN_ME, entry: "public", ops: false};
    const P = mkCtx(ovSrc, JSON.parse(JSON.stringify(J("overview_recover.json"))), {hash: "#/hosts/scm", filename: "overview.js", me: pubMe, fetch: mkFetch()});
    const pubDrw = drw(P, "#/hosts/scm/recover/srv-e");
    ok(!pubDrw.includes('data-recp="save"'), "公网只读管理员不得渲染保存策略按钮");
    const U = accCtx(JSON.parse(JSON.stringify(J("overview_recover.json"))), OWNER_ME, "#/hosts/scm");
    page(U, "#/hosts/scm/recover/srv-e");
    ok(!run(U, "DKEY"), "普通用户直访 #/hosts/scm/recover/srv-e 不得打开抽屉");
  });

  ta("overview", "#1807 自动拉起切主暂停原因展示与一键解除暂停（中英双语、防重入、同秒缓存同步）", async () => {
    const mkData = (prog, withRecoverView = true) => {
      const s = JSON.parse(JSON.stringify(J("overview_recover.json")));
      s.fleet.ops.t = s.generated;
      s.fleet.ops.auto_recover.server_time = s.generated;
      s.fleet.ops.auto_recover.progress = prog;
      if (withRecoverView && s.fleet.ops.recover_view) {
        s.fleet.ops.recover_view.server_time = s.generated;
        s.fleet.ops.recover_view.progress = JSON.parse(JSON.stringify(prog));
      } else {
        delete s.fleet.ops.recover_view;
      }
      return s;
    };
    const leaseProg = {"srv-d": {phase: "paused", reason: "lease_changed", remaining_s: 0, next_check_at: null, tier: null, new_sid: null, followup_task_id: null}};
    const plainProg = {"srv-d": {phase: "paused", remaining_s: 0, next_check_at: null, tier: null, new_sid: null, followup_task_id: null}};
    const otherReasonProg = {"srv-d": {phase: "paused", reason: "manual", remaining_s: 0, next_check_at: null, tier: null, new_sid: null, followup_task_id: null}};

    // 1. 普通暂停与非 lease_changed 原因保持原语义，不误显切主文案或解冻按钮
    for (const pr of [plainProg, otherReasonProg]) {
      const P0 = mkCtx(ovSrc, mkData(pr), {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME});
      const d0 = drw(P0, "#/hosts/scm/srv/srv-d");
      has(d0, "已暂停");
      has(d0, "自动拉起已暂停");
      ok(!d0.includes("切主已暂停") && !d0.includes("主备切换已暂停"), "非切主暂停不得误显切主文案");
      ok(!d0.includes('data-fop="skiprecover"'), "非切主暂停不得渲染解除暂停按钮");
      ok(run(P0, 'recoverPhaseMeta("paused").label') === "已暂停", "字符串 paused 应保持原语义");
    }

    // 2. 切主暂停在卡片（compact）仅体现原因与警告态，不渲染操作按钮；详情与策略抽屉渲染一键解除按钮
    let resolvePost = null, failPost = false;
    const posts = [];
    const baseData = mkData(leaseProg);
    const rvRef = JSON.parse(JSON.stringify(baseData.fleet.ops.recover_view));
    const fetchFn = async (u, opts) => {
      const url = String(u || "");
      const body = opts?.body ? JSON.parse(opts.body) : null;
      if (url === "fleet/recover.json") return {ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(rvRef))};
      if (url === "fleet/op/skip_recover") {
        posts.push(body);
        if (resolvePost) await new Promise(res => { resolvePost = res; });
        if (failPost) return {ok: false, status: 409, headers: {get: () => null}, json: async () => ({error: "主备状态未就绪"})};
        const ops = JSON.parse(JSON.stringify(baseData.fleet.ops));
        ops.t = baseData.generated; // 同秒响应，验证 RECOVER.data 不残留旧 badge
        ops.auto_recover.server_time = baseData.generated;
        ops.auto_recover.progress = {};
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ops};
      }
      return {ok: false, status: 501, headers: {get: () => null}, json: async () => ({error: "unsupported"})};
    };
    const A = mkCtx(ovSrc, baseData, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME, fetch: fetchFn});
    const scmHtml = page(A, "#/hosts/scm");
    clean(scmHtml, "#1807 scm 切主暂停卡片");
    const cardBar = (scmHtml.match(/<div class="rec-bar compact[\s\S]*?<\/div><\/div>/) || [""])[0];
    has(cardBar, "tone-warn");
    has(cardBar, 'data-rec-reason="lease_changed"');
    has(cardBar, "切主已暂停");
    has(cardBar, "主备切换已暂停自动拉起，核对平台作业后可解除");
    ok(!cardBar.includes('data-fop="skiprecover"'), "compact 卡片不得渲染解除暂停按钮");
    const srvDrw = drw(A, "#/hosts/scm/srv/srv-d");
    has(srvDrw, "切主已暂停");
    has(srvDrw, "主备切换已暂停自动拉起，核对平台作业后可解除");
    has(srvDrw, 'data-fop="skiprecover" data-id="srv-d" data-kind="0"');
    has(srvDrw, "解除暂停");

    // 3. 策略抽屉：先加载 RECOVER.data（同秒 server_time），再测在途防重入 + 失败恢复 + 成功清旧缓存
    await run(A, "recoverLoad(true)");
    const recDrw = drw(A, "#/hosts/scm/recover/srv-d");
    has(recDrw, "切主已暂停");
    has(recDrw, 'data-fop="skiprecover" data-id="srv-d" data-kind="0"');
    resolvePost = true;
    const inflight = run(A, 'fopAct("skiprecover", {ids: ["srv-d"], kind: "0"})');
    const busyDrw = el(A, "drwp").innerHTML;
    has(busyDrw, "解除中…");
    ok(/data-fop="skiprecover"[^>]*disabled/.test(busyDrw), "解除在途时按钮必须 disabled 防重入");
    await run(A, 'fopAct("skiprecover", {ids: ["srv-d"], kind: "0"})');
    ok(posts.length === 1, "在途重复调用不得发第二次 skip_recover");
    failPost = true;
    resolvePost();
    await inflight;
    has(el(A, "drwp").innerHTML, "主备状态未就绪");
    ok(!/data-fop="skiprecover"[^>]*disabled/.test(el(A, "drwp").innerHTML), "失败后须释放 disabled 以便重试");
    failPost = false;
    resolvePost = null;
    await run(A, 'fopAct("skiprecover", {ids: ["srv-d"], kind: "0"})');
    ok(posts.length === 2 && posts[1].id === "srv-d" && posts[1].skip === false, "skip_recover 必须显式传布尔 skip: false");
    const afterDrw = el(A, "drwp").innerHTML;
    ok(!afterDrw.includes("切主已暂停") && !afterDrw.includes('data-fop="skiprecover"'), "同秒响应后不得残留旧切主暂停 badge 或按钮");
    has(afterDrw, "已解除切主暂停");
    ok(run(A, "!!RECOVER.data?.policies?.['srv-d']"), "同步进度时须保留 RECOVER.data.policies");

    // 4. 权限门控：公网无 public_ops、无内网、备节点、离线均不显示按钮
    const pubMe = {...ADMIN_ME, entry: "public", ops: false};
    const P1 = mkCtx(ovSrc, mkData(leaseProg), {hash: "#/hosts/scm", filename: "overview.js", me: pubMe});
    ok(!drw(P1, "#/hosts/scm/srv/srv-d").includes('data-fop="skiprecover"'), "公网只读管理员不得渲染解除暂停按钮");
    const noLan = mkData(leaseProg); noLan.lan = {ok: false};
    const P2 = mkCtx(ovSrc, noLan, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME});
    ok(!drw(P2, "#/hosts/scm/srv/srv-d").includes('data-fop="skiprecover"'), "无内网时不得渲染解除暂停按钮");
    const sb = mkData(leaseProg); sb.server = {...(sb.server || {}), role: "standby"};
    const P3 = mkCtx(ovSrc, sb, {hash: "#/hosts/scm", filename: "overview.js", me: ADMIN_ME});
    ok(!drw(P3, "#/hosts/scm/srv/srv-d").includes('data-fop="skiprecover"'), "备节点不得渲染解除暂停按钮");
    const P4 = mkCtx(ovSrc, mkData(leaseProg), {hash: "#/hosts/scm", filename: "overview.js", protocol: "file:", me: ADMIN_ME});
    ok(!run(P4, "LIVE"), "离线夹具环境 LIVE 应为 false");
    ok(!drw(P4, "#/hosts/scm/srv/srv-d").includes('data-fop="skiprecover"'), "非 LIVE 模式不得渲染解除暂停按钮");

    // 5. 英文模式：切主暂停进度条、tooltip 与操作文案零汉字残留
    const enMe = {...ADMIN_ME, lang: "en", resolved_lang: "en"};
    const E = mkCtx(ovSrc, mkData(leaseProg), {hash: "#/hosts/scm", filename: "overview.js", me: enMe});
    const enDrw = drw(E, "#/hosts/scm/srv/srv-d");
    const enBar = (enDrw.match(/<div class="rec-bar[\s\S]*?<\/div><\/div>/) || [""])[0];
    has(enBar, "Paused (failover)");
    has(enBar, "Auto-recover paused after failover. Check platform jobs, then resume.");
    has(enBar, "Resume");
    const enMeta = run(E, `recoverPhaseMeta(${JSON.stringify(leaseProg["srv-d"])})`);
    const enTip = run(E, `recoverProgressText(${JSON.stringify(leaseProg["srv-d"])})`);
    const enMore = run(E, '[t("admin.rec_unfreeze_busy"), t("admin.rec_unfreeze_tip"), t("admin.rec_unfrozen_msg")].join(" ")');
    ok(!/[\u4e00-\u9fff]/.test(enBar.replace(/<[^>]+>/g, " ") + " " + enMeta.label + " " + enMeta.desc + " " + enTip + " " + enMore), "英文切主暂停进度条与提示文案不得含汉字");
  });

  ta("overview", "#1814 算力池管理员单池独立公平份额表、就地调权、项目展开与权限隔离", async () => {
    const mkSnap = () => {
      const S = structuredClone(OV);
      S.lan = {ok: true};
      S.server = {role: "primary"};
      S.projects = [
        {...OV.projects[0], id: "proj-own", title: "本人池项目", owner: "boss"},
        {...OV.projects[0], id: "proj-ext", title: "成员池项目", owner: "alice"},
      ];
      S.proj_meta = {
        "proj-ext": {title: "成员池项目", person: "Alice"},
        "proj-ghost": {title: "无调度行项目", person: "Alice"},
      };
      S.accounts = [
        {name: "boss", person: "Boss", role: "admin"},
        {name: "alice", person: "Alice", role: "user"},
        {name: "carol", person: "Carol", role: "user"},
        {name: "outsider", person: "Outsider", role: "user"},
      ];
      S.sched = {
        hl_h: 24,
        contended: true,
        cuse_sum: 20,
        people_n: 3,
        people_w: 4,
        cpeople_n: 3,
        cpeople_w: 4,
        projects: [
          {id: "proj-own", pk: "k-boss", person: "Boss", w: 1, pw: 9, use: 99, puse: 99, cards: 9, queued: 9, waiting: 0, wait_avg: 88, wait_n: 5, focus: null, paused: {until: null, hosts: null, by: "boss"}, totals: {gpu_h: 999, cpu_h: 888}},
          {id: "proj-ext", pk: "k-alice", person: "Alice", w: 2, pw: 7, use: 50, puse: 50, cards: 5, queued: 5, waiting: 0, wait_avg: 55, wait_n: 4, focus: {until: null, hosts: null}, paused: null, totals: {gpu_h: 777, cpu_h: 666}},
          {id: "proj-out", pk: "k-out", person: "Outsider", w: 1, pw: 1, use: 10, puse: 10, cards: 1, queued: 1, waiting: 0, wait_avg: 12, wait_n: 2, focus: null, paused: null},
        ],
      };
      const mkPool = (id, label, hosts, users, memberWeights, stats, shares, extra = {}) => ({
        id, host_id: "pool:" + id, label, exclusive: true, online: 1, total: 1, gpus: 4, free_gpus: 1, sched_free_gpus: 1,
        running: 2, queued: 1, hl_h: 24, contended: true, crank_n: stats.length,
        members: users, member_weights: memberWeights, hosts, shares, user_stats: stats,
        queue: {lists: 0, claims: {}, backlog: 0, items: []}, ...extra,
      });
      S.pool = {pools: [
        mkPool("pool-a", "池 A",
          [{id: "ha", label: "HA", online: true, gpus: 4, free_gpus: 1, running: 2, queued: 1}],
          ["alice"],
          {alice: 2},
          [
            {user: "boss", name: "Boss", pk: "k-boss", weight: 1, gpus: 1, running: 1, queued: 0, deserved: 1.3, active: true, puse: 4, cuse_sum: 10, used_pct: 40, deserved_pct: 33.33, crank: 2, gpu_h: 12, cpu_h: 24, avg_wait_s: 300, projects: {"proj-own": {running: 1, queued: 0}}},
            {user: "alice", name: "Alice", pk: "k-alice", weight: 2, gpus: 2, running: 1, queued: 1, deserved: 2.7, active: true, puse: 6, cuse_sum: 10, used_pct: 60, deserved_pct: 66.67, crank: 1, gpu_h: 30, cpu_h: 60, avg_wait_s: 120, projects: {"proj-ext": {running: 1, queued: 1}, "proj-ghost": {running: 0, queued: 0}}},
          ],
          [{user: "boss", name: "Boss", weight: 1, pct: 33.3, admin: true}, {user: "alice", name: "Alice", weight: 2, pct: 66.7}],
        ),
        mkPool("pool-b", "池 B",
          [{id: "hb", label: "HB", online: true, gpus: 4, free_gpus: 2, running: 1, queued: 0}],
          ["carol"],
          {carol: 1.5},
          [
            {user: "boss", name: "Boss", pk: "k-boss", weight: 1, gpus: 0, running: 0, queued: 0, deserved: 1.6, active: false, puse: 1, cuse_sum: 10, used_pct: 10, deserved_pct: 40, crank: 1, gpu_h: 2, cpu_h: 4, avg_wait_s: null, projects: {}},
            {user: "carol", name: "Carol", pk: "k-carol", weight: 1.5, gpus: 2, running: 1, queued: 0, deserved: 2.4, active: true, puse: 9, cuse_sum: 10, used_pct: 90, deserved_pct: 60, crank: 2, gpu_h: 18, cpu_h: 36, avg_wait_s: 60, projects: {}},
          ],
          [{user: "boss", name: "Boss", weight: 1, pct: 40, admin: true}, {user: "carol", name: "Carol", weight: 1.5, pct: 60}],
        ),
        mkPool("pool-ro", "私有池",
          [{id: "hr", label: "HR", online: true, gpus: 2, free_gpus: 1, running: 1, queued: 0}],
          ["carol"], {}, [{user: "carol", name: "Carol", pk: "k-carol", weight: 1, gpus: 1, running: 1, queued: 0, deserved: 2, active: true}],
          [{user: "carol", name: "Carol", weight: 1, pct: 100}],
          {readonly: true, owner: "carol"},
        ),
      ]};
      return S;
    };

    const admMe = {...ADMIN_ME, name: "boss", fleet_person: "Boss", account: true, write: true, ops: true, entry: "lan", scopes: ["admin"]};
    const A = accCtx(mkSnap(), admMe, "#/pool/public/pool-a");
    const tblOf = h => (h.split('<table class="schtbl">')[1] || "").split("</table>")[0];

    // 退池后仍能查看占用和展开任务，调其他成员的权重也不能给退池成员分配份额。
    const retired = mkSnap(), retiredPool = retired.pool.pools[0];
    retiredPool.members = [];
    retiredPool.member_weights = {};
    retiredPool.shares = retiredPool.shares.slice(0, 1);
    Object.assign(retiredPool.user_stats[1], {weight: 0, deserved: 0, deserved_pct: 0});
    const R = accCtx(retired, admMe, "#/pool/public/pool-a");
    const retiredTable = tblOf(page(R, "#/pool/public/pool-a"));
    has(retiredTable, "Alice"); has(retiredTable, "人员 ×0"); has(retiredTable, "占 2 卡 · 运行 1");
    has(retiredTable, 'data-pmw="pwu" data-v="boss"');
    ok(!retiredTable.includes('data-v="alice"'), "退池成员不得显示调权按钮");
    run(R, 'schedGrpToggle("pool-a:alice")');
    has(tblOf(el(R, "view").innerHTML), 'href="#/p/proj-ext"');
    run(R, 'poolApplyMemberWeight(D.pool.pools[0], "boss", 3, {boss: 3})');
    ok(run(R, 'D.pool.pools[0].total_w === 3 && D.pool.pools[0].user_stats[1].deserved === 0'), "退池成员不参与份额分配");

    // 1. 切换池 A / 池 B：严格隔离成员、权重与份额，绝不混入无权外池成员或全站 D.sched 行
    const htmlA = page(A, "#/pool/public/pool-a");
    const schA = tblOf(htmlA);
    has(schA, "Boss"); has(schA, "Alice");
    ok(!schA.includes("Carol") && !schA.includes("Outsider") && !schA.includes("proj-out"), "池 A 表不得混入池 B 成员 Carol 或全站外池成员 Outsider");
    has(schA, 'data-pmw="pwu" data-v="alice" data-pid="pool-a"');
    const htmlB = page(A, "#/pool/public/pool-b");
    const schB = tblOf(htmlB);
    has(schB, "Boss"); has(schB, "Carol");
    ok(!schB.includes("Alice") && !schB.includes("Outsider"), "池 B 表不得混入池 A 成员 Alice 或外池成员");
    has(schB, 'data-pmw="pwu" data-v="carol" data-pid="pool-b"');

    // 2. 展开成员旗下本池关联项目：展示链接、focus/paused 徽章、schedW、仅本池运行/排队数，且不泄露全站 pw/puse/wait_avg/totals
    page(A, "#/pool/public/pool-a");
    run(A, 'schedGrpToggle("pool-a:boss"); schedGrpToggle("pool-a:alice");');
    const expA = tblOf(el(A, "view").innerHTML);
    has(expA, 'href="#/p/proj-own"'); has(expA, "本人池项目");
    has(expA, "暂停中");
    has(expA, 'data-sch="wu" data-p="proj-own"');
    has(expA, 'data-sch="ur" data-p="proj-own"');
    has(expA, 'href="#/p/proj-ext"'); has(expA, "成员池项目");
    has(expA, "优先");
    has(expA, "运行 1 · 排队 1");
    ok(!expA.includes("999") && !expA.includes("888") && !expA.includes("777") && !expA.includes("88 分钟") && !expA.includes("99.0") && !expA.includes("50.0"),
      "展开子行严禁混入全站 D.sched 的 totals / wait_avg / puse");
    ok(!expA.includes('data-sch="f" data-p="proj-ghost"') && !expA.includes('data-sch="wu" data-p="proj-ghost"'),
      "未匹配 D.sched.projects 的子行不得渲染操作按钮");
    // 在单池展开子行里复用现有 schedAct 触发 /sched/focus（或 /sched/resume）
    run(A, `CALLS = []; fetch = (u, o) => { CALLS.push([u, o?.body ? JSON.parse(o.body) : null]); return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已恢复 proj-own"})}); };`);
    run(A, 'schedAct("ur", "proj-own");');
    await run(A, 'schedAct("urgo", "proj-own")');
    ok(run(A, 'JSON.stringify(CALLS[0])') === JSON.stringify(["sched/resume", {project: "proj-own"}]),
      "展开子行按钮应复用现有 POST sched/resume：" + run(A, "JSON.stringify(CALLS)"));

    // 3. 就地调整当前池成员权重：校验、Esc、防重入、POST api/pools/weight {id, user, weight}、回执与仅更新当前池
    const reqs = [];
    run(A, `CALLS = []; REQS = []; collectNow = () => {};`);
    A.fetch = (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      run(A, `CALLS.push(${JSON.stringify([u, body])})`);
      return new Promise(res => reqs.push({u, body, res}));
    };
    run(A, 'poolMemWAct("pwe", {pid: "pool-a", v: "alice"})');
    has(tblOf(el(A, "view").innerHTML), 'data-pmwin="alice"');
    run(A, 'poolMemWCancel()');
    ok(run(A, "PMW_EDIT") === null, "Esc 取消应清空 PMW_EDIT");
    run(A, 'poolMemWAct("pwe", {pid: "pool-a", v: "alice"}); poolMemWCommit("pool-a", "alice", "0")');
    has(el(A, "view").innerHTML, "0 到 1000");
    ok(reqs.length === 0, "非法权重不得发请求");
    run(A, 'poolMemWAct("pwu", {pid: "pool-a", v: "alice"}); poolMemWAct("pwu", {pid: "pool-a", v: "alice"})');
    ok(reqs.length === 1 && reqs[0].u === "api/pools/weight" && JSON.stringify(reqs[0].body) === JSON.stringify({id: "pool-a", user: "alice", weight: 3}),
      "步进 + 应防重入并仅发一次 api/pools/weight：{id,user,weight}，实际：" + JSON.stringify(reqs.map(x => [x.u, x.body])));
    has(tblOf(el(A, "view").innerHTML), 'data-pmw="pwu" data-v="alice" data-pid="pool-a" aria-label="调高权重" disabled');
    reqs.shift().res({ok: true, status: 200, json: async () => ({id: "pool-a", user: "alice", weight: 3, member_weights: {alice: 3}, changed: true, msg: "算力池「池 A」成员 alice 权重调整为 3"})});
    await new Promise(r => setImmediate(r));
    const afterW = run(A, '({aMw: D.pool.pools[0].member_weights, aAlice: D.pool.pools[0].user_stats[1].weight, aDesPct: D.pool.pools[0].user_stats[1].deserved_pct, bMw: D.pool.pools[1].member_weights})');
    ok(afterW.aMw.alice === 3 && afterW.aAlice === 3 && afterW.aDesPct === 75 && afterW.bMw.carol === 1.5,
      "调权成功后应仅同步 pool-a 权重与份额占比、绝不污染 pool-b：" + JSON.stringify(afterW));
    has(el(A, "view").innerHTML, "算力池「池 A」成员 alice 权重调整为 3");

    // 4. 新建算力池默认权重为空 {}，绝不串入上一池
    run(A, 'poolDrawer("pool-a")');
    ok(run(A, "PM.form.weights.alice") === 3, "编辑池 A 应载入刚调整后的权重 3");
    run(A, 'poolDrawer(null)');
    ok(run(A, 'JSON.stringify(PM.form.weights)') === "{}" && run(A, "PM.form.weightAdmins.size") === 0,
      "新建算力池 member_weights 初始必须为空 {}");

    // 5. 权限边界：普通用户、公网管理员、只读私有池、备节点、无内网均不渲染 data-pmw
    const uSnap = mkSnap();
    uSnap.pool.pools[0].user_stats = [{self: true, user: "alice", name: "Alice", weight: 2, gpus: 1, running: 1, queued: 0, deserved: 2, active: true, projects: {"proj-ext": {running: 1, queued: 0}}}];
    const uHtml = page(accCtx(uSnap, {...OWNER_ME, name: "alice", fleet_person: "Alice", admin: false, own: ["proj-ext"], pools: ["pool:pool-a"], pool_member: true}, "#/pool/public/pool-a"), "#/pool/public/pool-a");
    ok(!uHtml.includes("data-pmw=") && !uHtml.includes("data-sch-grp="), "普通用户不得渲染调权控件或项目展开按钮");
    const pubHtml = page(accCtx(mkSnap(), {...admMe, entry: "public"}, "#/pool/public/pool-a"), "#/pool/public/pool-a");
    ok(!pubHtml.includes("data-pmw="), "公网管理员不得渲染单池调权控件");
    const roHtml = page(accCtx(mkSnap(), admMe, "#/pool/public/pool-ro"), "#/pool/public/pool-ro");
    ok(!roHtml.includes("data-pmw="), "只读私有池不得渲染单池调权控件");
    const sbSnap = mkSnap(); sbSnap.server = {role: "standby"};
    ok(!page(accCtx(sbSnap, admMe, "#/pool/public/pool-a"), "#/pool/public/pool-a").includes("data-pmw="), "备节点不得渲染单池调权控件");
    const offSnap = mkSnap(); offSnap.lan = {ok: false};
    ok(!page(accCtx(offSnap, admMe, "#/pool/public/pool-a"), "#/pool/public/pool-a").includes("data-pmw="), "断内网不得渲染单池调权控件");

    // 6. 英文模式：单池表、就地调权控件与展开项目子行零汉字残留
    const enSnap = mkSnap();
    enSnap.pool.pools[0].label = "Pool A";
    enSnap.projects = [{...enSnap.projects[0], title: "Owner Proj"}, {...enSnap.projects[1], title: "Member Proj"}];
    enSnap.proj_meta = {"proj-ext": {title: "Member Proj", person: "Alice"}, "proj-ghost": {title: "Ghost Proj", person: "Alice"}};
    const E = mkCtx(ovSrc, enSnap, {hash: "#/pool/public/pool-a", filename: "overview.js", me: {...admMe, lang: "en", resolved_lang: "en"}});
    page(E, "#/pool/public/pool-a");
    run(E, 'schedGrpToggle("pool-a:boss"); schedGrpToggle("pool-a:alice");');
    const enSch = tblOf(el(E, "view").innerHTML);
    const enTxt = enSch.replace(/<[^>]+>/g, " ");
    ok(!/[\u4e00-\u9fff]/.test(enTxt) && !/[\u4e00-\u9fff]/.test(tips(enSch)),
      "英文模式单池调度表及悬停提示不得含汉字：" + enTxt.slice(0, 200));
  });

  ta("overview", "#1817 算力池按池管理员非抢占优先：抽屉切换与清权重、池卡徽章、单池置顶无调权、分母排除与英文模式", async () => {
    const mkPriSnap = () => {
      const S = structuredClone(OV);
      S.lan = {ok: true};
      S.server = {role: "primary"};
      S.projects = [
        {...OV.projects[0], id: "proj-adm", title: "管理池项目", owner: "boss"},
        {...OV.projects[0], id: "proj-a", title: "甲项目", owner: "alice"},
        {...OV.projects[0], id: "proj-b", title: "乙项目", owner: "bob"},
      ];
      S.proj_meta = {
        "proj-adm": {title: "管理池项目", person: "Boss"},
        "proj-a": {title: "甲项目", person: "Alice"},
        "proj-b": {title: "乙项目", person: "Bob"},
      };
      S.accounts = [
        {name: "boss", person: "Boss", role: "admin"},
        {name: "alice", person: "Alice", role: "user"},
        {name: "bob", person: "Bob", role: "user"},
      ];
      S.sched = {
        hl_h: 24, contended: true, cuse_sum: 10, people_n: 2, people_w: 3, cpeople_n: 2, cpeople_w: 3,
        projects: [
          {id: "proj-adm", pk: "k-boss", person: "Boss", w: 1, pw: 1, use: 10, puse: 10, cards: 2, queued: 0, waiting: 0, focus: null, paused: null},
          {id: "proj-a", pk: "k-alice", person: "Alice", w: 1, pw: 2, use: 6, puse: 6, cards: 1, queued: 0, waiting: 0, focus: null, paused: null},
          {id: "proj-b", pk: "k-bob", person: "Bob", w: 1, pw: 1, use: 4, puse: 4, cards: 1, queued: 0, waiting: 0, focus: null, paused: null},
        ],
      };
      S.pool = {pools: [
        {
          id: "pool-pri", host_id: "pool:pool-pri", label: "优先池", exclusive: true, admin_priority: true,
          online: 1, total: 1, gpus: 4, free_gpus: 0, sched_free_gpus: 0, running: 3, queued: 1,
          hl_h: 24, contended: true, crank_n: 2, total_w: 3, active_w: 3,
          members: ["alice", "bob"], member_weights: {alice: 2},
          hosts: [{id: "hp", label: "HP", online: true, gpus: 4, free_gpus: 0, running: 3, queued: 1}],
          shares: [
            {user: "alice", name: "Alice", weight: 2, pct: 66.7},
            {user: "bob", name: "Bob", weight: 1, pct: 33.3},
          ],
          user_stats: [
            {user: "boss", name: "Boss", pk: "k-boss", admin: true, admin_priority: true, weight: 0, gpus: 2, running: 1, queued: 0, deserved: 0, deserved_pct: 0, active: true, puse: 8, cuse_sum: 10, used_pct: 80, crank: null, gpu_h: 12, cpu_h: 24, avg_wait_s: 90, projects: {"proj-adm": {running: 1, queued: 0}}},
            {user: "alice", name: "Alice", pk: "k-alice", admin: false, weight: 2, gpus: 1, running: 1, queued: 1, deserved: 1.3, deserved_pct: 66.67, active: true, puse: 6, cuse_sum: 10, used_pct: 60, crank: 1, gpu_h: 10, cpu_h: 20, avg_wait_s: 120, projects: {"proj-a": {running: 1, queued: 1}}},
            {user: "bob", name: "Bob", pk: "k-bob", admin: false, weight: 1, gpus: 1, running: 1, queued: 0, deserved: 0.7, deserved_pct: 33.33, active: true, puse: 4, cuse_sum: 10, used_pct: 40, crank: 2, gpu_h: 8, cpu_h: 16, avg_wait_s: 180, projects: {"proj-b": {running: 1, queued: 0}}},
          ],
          queue: {lists: 0, claims: {}, backlog: 0, items: []},
        },
        {
          id: "pool-fair", host_id: "pool:pool-fair", label: "公平池", exclusive: true, admin_priority: false,
          online: 1, total: 1, gpus: 4, free_gpus: 2, sched_free_gpus: 2, running: 1, queued: 0,
          hl_h: 24, contended: false, crank_n: 0, total_w: 3, active_w: 1,
          members: ["alice", "bob"], member_weights: {},
          hosts: [{id: "hf", label: "HF", online: true, gpus: 4, free_gpus: 2, running: 1, queued: 0}],
          shares: [
            {user: "boss", name: "Boss", weight: 1, pct: 33.3, admin: true},
            {user: "alice", name: "Alice", weight: 1, pct: 33.3},
            {user: "bob", name: "Bob", weight: 1, pct: 33.3},
          ],
          user_stats: [
            {user: "boss", name: "Boss", pk: "k-boss", admin: true, admin_priority: false, weight: 1, gpus: 0, running: 0, queued: 0, deserved: 1.3, active: false, projects: {}},
            {user: "alice", name: "Alice", pk: "k-alice", admin: false, weight: 1, gpus: 1, running: 1, queued: 0, deserved: 1.3, active: true, projects: {}},
            {user: "bob", name: "Bob", pk: "k-bob", admin: false, weight: 1, pct: 33.3, gpus: 0, running: 0, queued: 0, deserved: 1.3, active: false, projects: {}},
          ],
          queue: {lists: 0, claims: {}, backlog: 0, items: []},
        },
        {
          id: "pool-priv-own", host_id: "pool:pool-priv-own", label: "本人私有池", owner: "boss", can_manage: true,
          exclusive: true, admin_priority: false, online: 1, total: 1, gpus: 2, free_gpus: 1, sched_free_gpus: 1,
          running: 1, queued: 0, members: ["boss"], member_weights: {},
          hosts: [{id: "hpv", label: "HPV", online: true, gpus: 2, free_gpus: 1, running: 1, queued: 0}],
          shares: [], user_stats: [], queue: {lists: 0, claims: {}, backlog: 0, items: []},
        },
      ]};
      return S;
    };
    const admMe = {...ADMIN_ME, name: "boss", fleet_person: "Boss", account: true, write: true, ops: true, entry: "lan", scopes: ["admin"]};
    const OPTS = {
      pools: [
        {id: "pool-pri", label: "优先池", hosts: ["hp"], members: ["alice", "bob", "boss"], member_weights: {alice: 2}, exclusive: true, admin_priority: true, worker_home: "/data/labmon", lists: 0},
        {id: "pool-fair", label: "公平池", hosts: ["hf"], members: ["alice", "bob"], member_weights: {boss: 4, alice: 2}, exclusive: true, admin_priority: false, worker_home: "/data/labmon", lists: 0},
        {id: "pool-priv-own", label: "本人私有池", owner: "boss", can_manage: true, label_opt: "", hosts: ["hpv"], members: ["boss"], member_weights: {}, exclusive: true, admin_priority: false, worker_home: "/data/labmon", lists: 0},
      ],
      hosts: [
        {id: "hp", label: "HP", worker_home: "/data/labmon", shared_root: "/data", gpus: 4, eligible: true, pool_id: "pool-pri"},
        {id: "hf", label: "HF", worker_home: "/data/labmon", shared_root: "/data", gpus: 4, eligible: true, pool_id: "pool-fair"},
        {id: "hpv", label: "HPV", worker_home: "/data/labmon", shared_root: "/data", gpus: 2, eligible: true, pool_id: "pool-priv-own"},
      ],
      fleet_servers: [],
      users: [{name: "alice", fleet_person: "Alice"}, {name: "bob", fleet_person: "Bob"}],
      admins: [{name: "boss", fleet_person: "Boss"}],
    };
    const A = accCtx(mkPriSnap(), admMe, "#/pool/public/pool-pri");
    const reqs = [];
    run(A, "POSTED = []; collectNow = () => {};");
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, status: 200, json: async () => structuredClone(OPTS)});
      const body = o?.body ? JSON.parse(o.body) : null;
      run(A, `POSTED.push(${JSON.stringify([u, body])})`);
      if (u === "api/pools/weight") return new Promise(res => reqs.push({u, body, res}));
      return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已保存", pool: {admin_priority: !!body?.admin_priority}})});
    };
    const tblOf = h => (h.split('<table class="schtbl">')[1] || "").split("</table>")[0];
    const tick = () => new Promise(r => setTimeout(r, 0));

    // 1. 池卡片徽章与成员排行（管理员 & 普通用户均可见；公平池不展示）
    const priHtml = page(A, "#/pool/public/pool-pri");
    clean(priHtml, "#1817 管理员优先池卡片与公平份额表");
    has(priHtml, 'data-pool-pri="1"');
    has(priHtml, "管理员优先");
    has(priHtml, "普通联合任务先用常规池。管理员项目在本池优先，不打断在跑任务。");
    const priRank = (priHtml.split('<div class="pm-sec">')[1] || "").split('<div class="pool-res-box">')[0];
    has(priRank, "管理员优先");
    ok(!priRank.includes("×0") && !priRank.includes("Boss：权重"), "成员实时排行不得将优先管理员显示为 ×0：" + priRank);
    const fairHtml = page(A, "#/pool/public/pool-fair");
    ok(!fairHtml.includes('data-pool-pri="1"'), "公平池卡片不得展示管理员优先徽章");

    // 2. 单池公平份额表：优先管理员置顶、无调权胶囊、无 ×0/×1/0% / 0%/未参与竞争、可展开项目
    const priTbl = tblOf(priHtml);
    const trRows = priTbl.match(/<tr class="sch-pp[\s\S]*?<\/tr>/g) || [];
    ok(trRows.length === 3 && trRows[0].includes("Boss") && trRows[1].includes("Alice") && trRows[2].includes("Bob"), "优先管理员应置顶于成员调度表");
    const bossRow = trRows[0];
    has(bossRow, "最高优先（非抢占）");
    has(bossRow, "最高优先 · 不占成员公平配额");
    has(bossRow, "占 2 卡 · 运行 1");
    has(bossRow, "12 卡·时 / 24 核·时");
    ok(!bossRow.includes("data-pmw=") && !bossRow.includes("×0") && !bossRow.includes("×1") && !bossRow.includes("0% / 0%") && !bossRow.includes("未参与竞争") && !bossRow.includes("竞争账面"),
      "优先管理员行不得渲染调权胶囊或误导性 0% / ×0 / ×1 / 竞争账面：" + bossRow);
    has(bossRow, 'data-sch-grp="pool-pri:boss"');
    page(A, "#/pool/public/pool-pri");
    run(A, 'schedGrpToggle("pool-pri:boss")');
    has(tblOf(el(A, "view").innerHTML), 'href="#/p/proj-adm"');
    // 门控：畸形快照即使省略/篡改优先管理员 weight 也不得允许调权或返回 1
    ok(run(A, 'poolStatWeight({admin_priority: true, weight: 5}) === 0 && poolStatWeight({admin_priority: true}) === 0'), "poolStatWeight 须始终为优先行返回 0");
    ok(run(A, '!canPoolMemberWeight(D.pool.pools[0], {admin_priority: true, weight: 5})'), "canPoolMemberWeight 须禁止优先管理员调权");
    run(A, 'poolMemWAct("pwu", {pid: "pool-pri", v: "boss"})');
    await run(A, 'poolMemWSet("pool-pri", "boss", 3)');
    ok(reqs.length === 0, "点击优先管理员调权不得发请求");

    // 就地调普通成员权重：分母排除优先管理员，容量扣除优先管理员占卡 2 张（4-2=2），普通成员份额之和仍为 100%
    run(A, 'poolMemWAct("pwu", {pid: "pool-pri", v: "alice"})');
    ok(reqs.length === 1 && reqs[0].body.user === "alice" && reqs[0].body.weight === 3, "普通成员照常发起调权请求");
    reqs.shift().res({ok: true, status: 200, json: async () => ({id: "pool-pri", user: "alice", weight: 3, member_weights: {alice: 3}, changed: true, msg: "已调权"})});
    await new Promise(r => setImmediate(r));
    const stAfter = run(A, '(() => { const p = D.pool.pools[0]; return {tw: p.total_w, boss: p.user_stats[0], alice: p.user_stats[1], bob: p.user_stats[2], shares: p.shares}; })()');
    ok(stAfter.tw === 4 && stAfter.boss.weight === 0 && stAfter.boss.deserved === 0 && stAfter.boss.deserved_pct === 0
      && stAfter.alice.deserved === 1.5 && stAfter.bob.deserved === 0.5
      && Math.abs(stAfter.alice.deserved_pct + stAfter.bob.deserved_pct - 100) < 0.01
      && stAfter.shares[0].pct === 75 && stAfter.shares[1].pct === 25,
      "调权后应扣除优先占卡 2 卡并仅按普通成员归一化：" + JSON.stringify(stAfter));

    // 3. 普通用户视角：同样看到池卡徽章与表内「最高优先（非抢占）」，但无编辑/调权/展开入口
    const uSnap = mkPriSnap();
    uSnap.pool.pools = [uSnap.pool.pools[0]];
    uSnap.pool.pools[0].user_stats = [
      {admin_priority: true, other: true, name: "Boss", weight: 0, gpus: 2, running: 1, queued: 0, deserved: 0, active: true, crank: null},
      {self: true, user: "alice", name: "Alice", weight: 2, gpus: 1, running: 1, queued: 1, deserved: 1.3, deserved_pct: 66.67, active: true, puse: 6, cuse_sum: 10, used_pct: 60, crank: 1},
    ];
    const uHtml = page(accCtx(uSnap, {...OWNER_ME, name: "alice", fleet_person: "Alice", admin: false, own: ["proj-a"], pools: ["pool:pool-pri"], pool_member: true}, "#/pool/public/pool-pri"), "#/pool/public/pool-pri");
    has(uHtml, 'data-pool-pri="1"');
    has(uHtml, "最高优先（非抢占）");
    has(uHtml, "最高优先 · 不占成员公平配额");
    ok(!uHtml.includes("data-pmw=") && !uHtml.includes("data-sch-grp=") && !uHtml.includes('data-drw="#/pool/edit/'),
      "普通用户不得出现调权、展开或编辑按钮");

    // 4. 新建/编辑抽屉：共有池 .seg 切换、隐藏管理员权重与按钮、普通成员 100% 预览、关闭不恢复旧权重、私有池隐藏
    page(A, "#/pool/new");
    await tick();
    const newDrw = el(A, "drwp").innerHTML;
    clean(newDrw, "#1817 新建算力池抽屉");
    has(newDrw, 'data-pl="admin_priority" data-v="0"');
    has(newDrw, 'data-pl="admin_priority" data-v="1"');
    has(newDrw, "公平份额（默认）"); has(newDrw, "管理员非抢占优先");
    has(newDrw, "管理员项目优先使用本池，普通联合任务先用常规池。首选池忙时可由其他池接单，不打断在跑任务。");
    ok(run(A, "PM.form.admin_priority === false"), "新建默认 admin_priority 应为 false");
    ok(!/<select\b/i.test(newDrw), "抽屉不使用原生 <select>");

    page(A, "#/pool/edit/pool-fair");
    await tick();
    ok(run(A, "PM.form.admin_priority === false && PM.form.weights.boss === 4"), "编辑公平池应载入原值与管理员权重");
    has(el(A, "drwp").innerHTML, "Boss");
    has(el(A, "drwp").innerHTML, 'data-pw-share="boss"');
    run(A, 'poolAct("admin_priority", {v: "1"})');
    const priOnDrw = el(A, "drwp").innerHTML;
    ok(!priOnDrw.includes('data-pl="pwaddadm"') && !priOnDrw.includes('data-pl="pwrmadm"') && !priOnDrw.includes('data-pw-share="boss"'),
      "开启优先后应隐藏管理员权重条目与 + 为管理员设权重按钮");
    has(priOnDrw, 'data-pw-share="alice">67%'); has(priOnDrw, 'data-pw-share="bob">33%');
    // 关闭优先不得恢复此前清理掉的管理员旧权重
    run(A, 'poolAct("admin_priority", {v: "0"})');
    ok(run(A, "!(" + JSON.stringify("boss") + " in PM.form.weights) && PM.form.weightAdmins.size === 0"), "关闭优先不得恢复旧管理员权重");
    has(el(A, "drwp").innerHTML, 'data-pl="pwaddadm" data-v="boss"');
    // 再开启并保存，验证请求体带 admin_priority: true 且不含 boss 权重
    run(A, "POSTED = []");
    run(A, 'poolAct("admin_priority", {v: "1"})');
    await run(A, 'poolAct("save", {})');
    const savedPri = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(savedPri && savedPri[1].admin_priority === true && !("boss" in (savedPri[1].member_weights || {})) && savedPri[1].member_weights.alice === 2,
      "开启优先保存请求体须带 admin_priority: true 并排除管理员权重：" + JSON.stringify(savedPri));

    // 私有池不展示 admin_priority 开关且保存不提交 admin_priority
    page(A, "#/pool/edit/pool-priv-own");
    await tick();
    ok(!el(A, "drwp").innerHTML.includes('data-pl="admin_priority"'), "私有池不得展示管理员优先开关");
    run(A, "POSTED = []");
    await run(A, 'poolAct("save", {})');
    const savedPriv = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(savedPriv && !savedPriv[1].admin_priority, "私有池保存不得开启 admin_priority：" + JSON.stringify(savedPriv));

    // 5. 英文模式：池卡徽章、单池调度表、抽屉与悬停提示零汉字残留
    const enSnap = mkPriSnap();
    enSnap.pool.pools[0].label = "Priority Pool";
    enSnap.pool.pools[1].label = "Fair Pool";
    enSnap.pool.pools[2].label = "Private Pool";
    enSnap.projects = [
      {...enSnap.projects[0], title: "Admin Proj"},
      {...enSnap.projects[1], title: "Alice Proj"},
      {...enSnap.projects[2], title: "Bob Proj"},
    ];
    enSnap.proj_meta = {"proj-adm": {title: "Admin Proj", person: "Boss"}, "proj-a": {title: "Alice Proj", person: "Alice"}, "proj-b": {title: "Bob Proj", person: "Bob"}};
    const E = mkCtx(ovSrc, enSnap, {hash: "#/pool/public/pool-pri", filename: "overview.js", me: {...admMe, lang: "en", resolved_lang: "en"}});
    const enPage = page(E, "#/pool/public/pool-pri");
    has(enPage, "Admin priority");
    has(enPage, "Top priority (non-preemptive)");
    has(enPage, "Top priority · outside member quota");
    E.fetch = async u => ({ok: true, status: 200, json: async () => structuredClone({...OPTS, pools: OPTS.pools.map(p => ({...p, label: p.id}))})});
    page(E, "#/pool/edit/pool-pri");
    await tick();
    const enDrw = el(E, "drwp").innerHTML;
    has(enDrw, "Admin non-preemptive priority");
    const enBlob = [enPage, enDrw].map(h => h.replace(/<[^>]+>/g, " ") + " " + tips(h)).join(" ");
    ok(!/[\u4e00-\u9fff]/.test(enBlob), "英文模式管理员优先页面/抽屉/悬停提示不得含汉字：" + enBlob.match(/.{0,15}[\u4e00-\u9fff].{0,15}/)?.[0]);
  });
}
