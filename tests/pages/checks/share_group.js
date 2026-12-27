// #1848 PR-2：同共享盘共有池公平份额互通组、状态徽章、本池/互通双口径与管理员显式权重（×1 与移除）行为检查。
"use strict";

module.exports = function registerShareGroup(ctx) {
  const {ta, ovSrc, J, mkCtx, accCtx, ADMIN_ME, OWNER_ME, run, el, page, ok, has, clean, tips} = ctx;
  const SG = J("overview_share_group.json");
  const admMe = {...ADMIN_ME, name: "admin_a", fleet_person: "AdminA", account: true, write: true, ops: true, entry: "lan", scopes: ["admin"]};
  const tick = () => new Promise(r => setTimeout(r, 0));
  const tblOf = h => (h.split('<table class="schtbl">')[1] || "").split("</table>")[0];
  const baseOpts = () => ({
    pools: [
      {id: "pool-alpha", label: "Alpha Pool", hosts: ["srv-a"], members: ["member_a", "member_b"], member_weights: {admin_a: 1, member_a: 2},
       exclusive: true, admin_priority: false, share_group: "grp-main", worker_home: "/data/disk1", lists: 0},
      {id: "pool-beta", label: "Beta Pool", hosts: ["srv-b"], members: ["member_a", "member_b"], member_weights: {},
       exclusive: true, admin_priority: false, share_group: "grp-main", worker_home: "/data/disk1", lists: 0},
      {id: "pool-other", label: "Other Drive Pool", hosts: ["srv-x"], members: ["member_a"], member_weights: {},
       exclusive: true, admin_priority: false, share_group: "grp-disk2", worker_home: "/data/disk2", lists: 0},
      {id: "pool-priv", label: "Private Pool", owner: "admin_a", can_manage: true, hosts: ["srv-p"], members: ["admin_a"], member_weights: {},
       exclusive: true, admin_priority: false, worker_home: "/data/disk1", lists: 0},
    ],
    hosts: [
      {id: "srv-a", label: "SRV-A", worker_home: "/data/disk1", shared_root: "/data", gpus: 4, eligible: true, pool_id: "pool-alpha"},
      {id: "srv-b", label: "SRV-B", worker_home: "/data/disk1", shared_root: "/data", gpus: 2, eligible: true, pool_id: "pool-beta"},
      {id: "srv-x", label: "SRV-X", worker_home: "/data/disk2", shared_root: "/data2", gpus: 2, eligible: true, pool_id: "pool-other"},
      {id: "srv-p", label: "SRV-P", worker_home: "/data/disk1", shared_root: "/data", gpus: 2, eligible: true, pool_id: "pool-priv"},
      {id: "srv-n", label: "SRV-N", worker_home: "/data/disk1", shared_root: "/data", gpus: 2, eligible: true, pool_id: null},
    ],
    fleet_servers: [],
    users: [{name: "member_a", fleet_person: "MemberA"}, {name: "member_b", fleet_person: "MemberB"}],
    admins: [{name: "admin_a", fleet_person: "AdminA"}, {name: "admin_b", fleet_person: "AdminB"}],
  });

  ta("overview", "#1848 池卡互通状态徽章、双口径竞争用量与后端分母透传", async () => {
    const A = accCtx(structuredClone(SG), admMe, "#/pool/public/pool-alpha");
    const hAlpha = page(A, "#/pool/public/pool-alpha");
    clean(hAlpha, "#1848 互通生效池页");
    has(hAlpha, 'data-pool-share="active"');
    has(hAlpha, "互通 · grp-main");
    const tAlpha = tblOf(hAlpha);
    has(tAlpha, "本池 1.5 · 互通组 6.5 卡·时");
    has(tAlpha, "33%");
    has(tAlpha, "50%");
    ok(!tAlpha.includes("15.5"), "份额表不得按可见行自行重算全组公平分母");
    has(tAlpha, "未设权");
    has(tAlpha, "不入公平账");
    has(tAlpha, 'data-pmw="pwone" data-v="admin_b" data-pid="pool-alpha"');
    has(tAlpha, 'data-pmw="pwrmadm" data-v="admin_a" data-pid="pool-alpha"');
    const hBeta = page(A, "#/pool/public/pool-beta");
    has(hBeta, 'data-pool-share="pending"');
    has(hBeta, 'data-pool-share-note="pending"');
    has(tblOf(hBeta), "排名待同步");
    const hUnsup = page(A, "#/pool/public/pool-unsup");
    has(hUnsup, 'data-pool-share="unsupported"');
    has(hUnsup, 'data-pool-share-note="unsupported"');
    const hUnavail = page(A, "#/pool/public/pool-unavail");
    has(hUnavail, 'data-pool-share="unavailable"');
    has(hUnavail, 'data-pool-share-note="unavailable"');
    const hSingle = page(A, "#/pool/public/pool-single");
    has(hSingle, 'data-pool-share="single"');
    has(hSingle, "单池 · grp-solo");
  });

  ta("overview", "#1848 单池表管理员一键设 ×1 入账与移除权重请求载荷", async () => {
    const A = accCtx(structuredClone(SG), admMe, "#/pool/public/pool-alpha");
    const calls = [];
    run(A, "collectNow = () => {};");
    A.fetch = (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (body?.weight === 1) {
        return Promise.resolve({ok: true, status: 200, json: async () => ({id: body.id, user: body.user, weight: 1, member_weights: {admin_a: 1, admin_b: 1, member_a: 2}, changed: true, share_state: "pending", msg: "已设为 ×1"})});
      }
      return Promise.resolve({ok: true, status: 200, json: async () => ({id: body.id, user: body.user, weight: 1, member_weights: {admin_b: 1, member_a: 2}, changed: true, share_state: "pending", msg: "已移除"})});
    };
    page(A, "#/pool/public/pool-alpha");
    await run(A, 'poolMemWAct("pwone", {pid: "pool-alpha", v: "admin_b"})');
    ok(calls.length === 1 && calls[0][0] === "api/pools/weight" && JSON.stringify(calls[0][1]) === JSON.stringify({id: "pool-alpha", user: "admin_b", weight: 1}),
      "一键设 ×1 入账请求不对：" + JSON.stringify(calls));
    ok(run(A, 'D.pool.pools[0].user_stats[1].fair_exempt === false && D.pool.pools[0].user_stats[1].weight === 1 && D.pool.pools[0].share_state === "pending"'),
      "设 ×1 后应清除豁免并进入待同步");
    page(A, "#/pool/public/pool-alpha");
    await run(A, 'poolMemWAct("pwrmadm", {pid: "pool-alpha", v: "admin_a"})');
    ok(calls.length === 2 && calls[1][0] === "api/pools/weight" && JSON.stringify(calls[1][1]) === JSON.stringify({id: "pool-alpha", user: "admin_a", weight: null}),
      "移除管理员权重请求不对：" + JSON.stringify(calls));
    ok(run(A, 'D.pool.pools[0].user_stats[0].fair_exempt === true && D.pool.pools[0].user_stats[0].weight === 0'),
      "移除后应标为豁免且权重归零");
  });

  ta("overview", "#1848 抽屉互通组分段切换、同盘胶囊、filterMenu、跨盘校验与管理员显式 ×1 保存", async () => {
    const A = accCtx(structuredClone(SG), admMe, "#/pool/public/pool-alpha");
    run(A, "POSTED = []; collectNow = () => {};");
    let opts = baseOpts();
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, status: 200, json: async () => structuredClone(opts)});
      const body = o?.body ? JSON.parse(o.body) : null;
      run(A, `POSTED.push(${JSON.stringify([u, body])})`);
      return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已保存", share_state: "pending", pool: {id: body?.id}})});
    };
    page(A, "#/pool/edit/pool-alpha");
    await tick();
    const d0 = el(A, "drwp").innerHTML;
    clean(d0, "#1848 互通池编辑抽屉");
    has(d0, 'data-pl="share_mode" data-v="independent"');
    has(d0, 'data-pl="share_mode" data-v="shared"');
    has(d0, 'data-pl="share_pick" data-v="grp-main"');
    ok(!d0.includes('data-pl="share_pick" data-v="grp-disk2"'), "异盘组名不应出现在同盘快捷胶囊里");
    ok(!/<select\b/i.test(d0), "抽屉禁原生 <select>");
    ok(run(A, "PM.form.weights.admin_a === 1 && PM.form.weightAdmins.has('admin_a')"), "编辑抽屉须保留管理员显式权重 1");
    run(A, 'poolInput({dataset: {plf: "share_group"}, value: "grp-disk2"}, "change")');
    has(el(A, "drwp").innerHTML, "已用于其他共享盘");
    run(A, 'poolInput({dataset: {plf: "share_group"}, value: "bad!"}, "change")');
    has(el(A, "drwp").innerHTML, "最多 32 位");
    run(A, 'poolAct("share_pick", {v: "grp-main"}); poolAct("pwaddadm", {v: "admin_b"});');
    run(A, 'poolAct("pwu", {v: "admin_a"}); poolAct("pwd", {v: "admin_a"});');
    ok(run(A, "PM.form.weights.admin_a === 1 && PM.form.weights.admin_b === 1"), "管理员步进回 1 与加入默认须保留显式 1");
    await run(A, 'poolAct("save", {})');
    const s1 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s1 && s1[1].share_group === "grp-main" && s1[1].member_weights.admin_a === 1 && s1[1].member_weights.admin_b === 1,
      "保存载荷须保留管理员显式权重 1 与 share_group：" + JSON.stringify(s1));
    run(A, "POSTED = []");
    page(A, "#/pool/edit/pool-alpha");
    await tick();
    run(A, 'poolAct("share_mode", {v: "independent"}); poolAct("pwrmadm", {v: "admin_a"});');
    await run(A, 'poolAct("save", {})');
    const s2 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s2 && s2[1].share_group === null && !("admin_a" in (s2[1].member_weights || {})),
      "独立记账且移除管理员权重后载荷须传 share_group: null 且不含 admin_a：" + JSON.stringify(s2));
    // 私有池不展示互通组配置且不传 share_group
    run(A, "POSTED = []");
    page(A, "#/pool/edit/pool-priv");
    await tick();
    ok(!el(A, "drwp").innerHTML.includes('data-pl="share_mode"'), "个人池不得显示公平份额记账区块");
    await run(A, 'poolAct("save", {})');
    const s3 = run(A, 'POSTED.find(x => x[0] === "api/pools/save")');
    ok(s3 && !("share_group" in s3[1]), "个人池保存载荷不得带 share_group");
    // ≥6 个同盘已有组名时切换复用 filterMenu
    opts = baseOpts();
    for (let i = 1; i <= 6; i++) {
      opts.pools.push({id: `pool-g${i}`, label: `G${i}`, hosts: [], members: [], member_weights: {}, exclusive: true, share_group: `grp-0${i}`, worker_home: "/data/disk1", lists: 0});
    }
    page(A, "#/pool/edit/pool-alpha");
    await tick();
    const dMany = el(A, "drwp").innerHTML;
    has(dMany, 'data-fmenu="pool:share_group"');
    ok(!/<select\b/i.test(dMany), "≥6 组名须用 filterMenu 而非原生 <select>");
  });

  ta("overview", "#1848 普通成员权限脱敏与英文模式零汉字残留", async () => {
    const uSnap = structuredClone(SG);
    const p = uSnap.pool.pools[0];
    delete p.share_group;
    p.share_pools = ["pool-alpha"];
    p.share_pool_count = 2;
    p.my_stat = {gpus: 1, running: 1, queued: 1, weight: 2, deserved_all: 1.5, deserved_active: 1.5, puse: 6.5, local_puse: 1.5, crank: 1, crank_n: 3};
    p.user_stats = [
      {self: true, user: "member_a", name: "MemberA", weight: 2, gpus: 1, running: 1, queued: 1, deserved: 1.5, active: true, puse: 6.5, local_puse: 1.5, cuse_sum: 20, used_pct: 32.5, deserved_pct: 50, crank: 1},
      {other: true, name: "MemberB", weight: 1, gpus: 0, running: 0, queued: 0, deserved: 0.75, active: false, puse: 4.0, local_puse: 3.0, cuse_sum: 20, used_pct: 20, deserved_pct: 25, crank: 2},
    ];
    uSnap.pool.pools = [p];
    const uHtml = page(accCtx(uSnap, {...OWNER_ME, name: "member_a", fleet_person: "MemberA", admin: false, own: ["proj-a"], pools: ["pool:pool-alpha"], pool_member: true}, "#/pool/public/pool-alpha"), "#/pool/public/pool-alpha");
    has(uHtml, "互通 · 2 池");
    has(uHtml, "另有 1 个池");
    has(uHtml, "本池 1.5 · 互通组 6.5 卡·时");
    ok(!uHtml.includes("grp-main") && !uHtml.includes("data-pmw="), "普通成员不得泄露组名或显示调权按钮");

    const enSnap = structuredClone(SG);
    enSnap.pool.pools = enSnap.pool.pools.slice(0, 2);
    enSnap.projects = (enSnap.projects || []).map(x => ({...x, title: x.id}));
    const E = mkCtx(ovSrc, enSnap, {hash: "#/pool/public/pool-alpha", filename: "overview.js", me: {...admMe, lang: "en", resolved_lang: "en"}});
    const enPage = page(E, "#/pool/public/pool-alpha");
    has(enPage, "Shared · grp-main");
    has(enPage, "This pool 1.5 · Group 6.5 GPU·h");
    has(enPage, "Set ×1");
    E.fetch = async u => ({ok: true, status: 200, json: async () => baseOpts()});
    page(E, "#/pool/edit/pool-alpha");
    await tick();
    const enDrw = el(E, "drwp").innerHTML;
    has(enDrw, "Fair-share accounting");
    has(enDrw, "Shared group");
    const enBlob = [enPage, enDrw].map(h => h.replace(/<[^>]+>/g, " ") + " " + tips(h)).join(" ");
    ok(!/[\u4e00-\u9fff]/.test(enBlob), "英文模式互通组页面/抽屉/提示不得含汉字：" + enBlob.match(/.{0,15}[\u4e00-\u9fff].{0,15}/)?.[0]);
  });
};
