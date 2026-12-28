// #1750 PR-2：管理员两层只读排障、他人项目独立抽屉、零写按钮守卫与普通用户强隔离回归测试
"use strict";

module.exports = function register(ctx) {
  const {t, ok, has, run, el, ovCtx, accCtx, pjCtx, page, app, ADMIN_ME, USER_ME, J, RR, clean} = ctx;
  const OV = J("overview_auth_scope.json");
  const PJ_RO = J("project_auth_scope_ro.json");

  const makeAllSnap = () => {
    const base = JSON.parse(JSON.stringify(OV));
    const ext = base._auth_scope_all;
    delete base._auth_scope_all;
    base.scope = "all";
    base.hosts.push(...ext.hosts);
    base.pool.pools.push(...ext.pools);
    base.colab_pools.push(...ext.colab_pools);
    base.projects.push(...ext.projects.filter(p => !p.archived));
    base.archived.push(...ext.projects.filter(p => p.archived));
    return {all: base, ext};
  };

  t("auth_scope", "页头范围开关仅管理员可见，普通用户完全不渲染", () => {
    const ADM = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const hAdm = page(ADM, "#/hosts");
    const topAdm = el(ADM, "top").innerHTML;
    has(topAdm, "我的与公共");
    has(topAdm, "全部（含他人个人机）");
    has(topAdm, 'data-vscope="all"');
    ok(!topAdm.includes("<select"), "范围开关不得使用原生 <select>");
    clean(hAdm, "管理员主机页");

    page(ADM, "#/pool");
    has(el(ADM, "top").innerHTML, "全部（含他人私有）");
    page(ADM, "#/colab");
    has(el(ADM, "top").innerHTML, "全部（含他人私有）");

    const USR = accCtx(OV, {...USER_ME, name: "amy", admin: false, account: true, write: true}, "#/hosts");
    for (const r of ["#/hosts", "#/pool", "#/colab", "#/"]) {
      page(USR, r);
      ok(!el(USR, "top").innerHTML.includes("data-vscope"), `普通用户 ${r} 顶栏不得渲染范围开关`);
      ok(!el(USR, "view").innerHTML.includes("data-vscope"), `普通用户 ${r} 视图不得渲染范围开关`);
      ok(!el(USR, "side").innerHTML.includes("他人项目"), `普通用户 ${r} 侧栏不得出现他人项目入口`);
    }
  });

  t("auth_scope", "scope=all 他人个人机卡片与抽屉展示只读提示且零写操作按钮", () => {
    const {all} = makeAllSnap();
    const ADM = accCtx(all, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM, 'VIEW_SCOPE = "all";');
    const hostsHtml = page(ADM, "#/hosts");
    has(hostsHtml, "个人 · amy");
    has(hostsHtml, "Amy 个人工作站");
    ok(!hostsHtml.includes('data-wstart="pc-amy-01"'), "他人个人机卡片不得有启动 worker 按钮");

    const assertRoHostDrawer = (ctx, label) => {
      const drw = page(ctx, "#/host-drw/pc-amy-01");
      has(drw, "他人个人主机 · 仅排障只读（控制权归机主）", `${label} 应显示只读横幅`);
      has(drw, 'data-host-ro="1"', `${label} 应带 data-host-ro 标记`);
      has(drw, "RTX 4090", `${label} 应正常渲染硬件 GPU`);
      has(drw, "CPU", `${label} 应正常渲染 CPU`);
      has(drw, "内存", `${label} 应正常渲染内存`);
      has(drw, "运行中", `${label} 应正常渲染状态`);
      has(drw, "train_amy", `${label} 应正常渲染在跑任务`);
      has(drw, 'data-fold="rec:host-drw"', `${label} 应正常渲染记录与事件卡`);
      has(drw, "事件", `${label} 应渲染事件页签`);
      const tabsHtml = run(ctx, 'hostRecTabs(D.hosts.find(x => x.id === "pc-amy-01")).map(t => t.body()).join("\\n")');
      for (const bad of ['data-wstart="pc-amy-01"', 'data-swk="open-stop"', "#/ext/pc-amy-01", "#/ext/share/pc-amy-01", "data-hmaint-pop=", 'data-reg="adopt"', 'data-wclean="open"']) {
        ok(!drw.includes(bad) && !tabsHtml.includes(bad), `${label} 不得包含写操作 ${bad}`);
      }
      clean(drw, label);
    };
    assertRoHostDrawer(ADM, "他人个人机抽屉（完整快照）");

    // 回归防线：缺省 log/done/series/waiting/overrides/queues/external 与 j.files 时不得抛 TypeError
    const sparseAll = JSON.parse(JSON.stringify(all));
    const amy = sparseAll.hosts.find(x => x.id === "pc-amy-01");
    delete amy.log;
    delete amy.done;
    delete amy.series;
    delete amy.status.waiting;
    delete amy.status.overrides;
    delete amy.status.queues;
    delete amy.status.external;
    amy.status.local = {jobs: [{project: "proj-amy", job: "j1", bytes: 1024, heal: true}]};
    const ADM_SP = accCtx(sparseAll, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM_SP, 'VIEW_SCOPE = "all";');
    assertRoHostDrawer(ADM_SP, "他人个人机抽屉（缺省数组字段）");
  });

  t("auth_scope", "scope=all 算力池与 Colab 私有池只读排障并隐藏所有控制/凭据/旧权重按钮", () => {
    const {all} = makeAllSnap();
    const ADM = accCtx(all, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM, 'VIEW_SCOPE = "all";');
    const pHtml = page(ADM, "#/pool/public/pool-amy");
    has(pHtml, "他人私有池 · 仅排障只读");
    has(pHtml, 'data-pool-ro="1"');
    ok(!pHtml.includes("#/pool/edit/pool-amy"), "他人私有算力池不得有编辑池按钮");
    ok(!run(ADM, 'canPoolManage(D.pool.pools.find(x => x.id === "pool-amy"))'), "canPoolManage 对只读池必须为 false");

    const cHtml = page(ADM, "#/colab/shared/colab%3Aamy");
    has(cHtml, "他人私有池 · 仅排障只读");
    has(cHtml, 'data-colab-ro="1"');
    ok(!el(ADM, "top").innerHTML.includes("data-colab-oauth-btn"), "观察者池顶栏不得出现 Drive OAuth 入口");
    ok(!cHtml.includes("#/colab/grab/colab%3Aamy"), "观察者池不得出现抢卡策略入口");
    ok(!cHtml.includes('data-cp-act="adopt"'), "观察者池不得出现收编按钮");
    ok(!cHtml.includes('data-cp-act="leave-pool"'), "观察者池不得出现退出池按钮");
    ok(!cHtml.includes('data-cp-act="sync-provider"'), "观察者池不得出现同步供给端按钮");
    ok(!cHtml.includes('data-ced="save"'), "观察者池不得出现保存设置按钮");
    ok(!run(ADM, 'colabCanManageWeights(D.colab_pools.find(x => x.pool_id === "colab:amy"))'), "非池主管理员不得修改 Colab 池权重");
  });

  t("auth_scope", "侧栏他人项目 (M) 独立抽屉分组搜索与只读管理/归档生命周期边界", () => {
    const {all, ext} = makeAllSnap();
    const ADM = accCtx(all, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM, `OTHER_PROJS.items = ${JSON.stringify(ext.projects.filter(p => !p.archived))}; OTHER_PROJS.loaded = true;`);
    page(ADM, "#/");
    const sd = el(ADM, "side").innerHTML;
    has(sd, "他人项目 (2)");
    has(sd, 'href="#/other-projects"');
    ok(!sd.includes("Amy 视觉微调"), "日常侧栏项目列表不得混入他人项目");

    const drw = page(ADM, "#/other-projects");
    has(drw, 'data-otherp-owner="amy"');
    has(drw, 'data-otherp-owner="bob"');
    has(drw, "Amy 视觉微调");
    has(drw, "Bob 语音基线");
    has(drw, '<a class="otherp-row" href="#/p/proj-amy" data-otherp-id="proj-amy">');
    has(drw, '<a class="otherp-row" href="#/p/proj-bob" data-otherp-id="proj-bob">');
    has(drw, 'class="otherp-chev"');
    ok(!drw.includes("otherp_open_btn") && !drw.includes('>查看</a>'), "整行可点后不得保留重复的查看按钮");
    ok(!drw.includes("<select"), "他人项目筛选不得使用原生 <select>");
    has(drw, 'class="seg otherp-seg"');
    has(drw, 'data-otherp="filter" data-v="active"');
    has(drw, "1 告警 · 1 在跑 · 共 1");
    clean(drw, "他人项目抽屉默认视图");

    // 活跃筛选（含在跑或告警）应过滤仅等待/空闲的分组
    run(ADM, 'otherProjsAct("filter", {v: "active"});');
    const actHtml = el(ADM, "drwp").innerHTML;
    has(actHtml, "Amy 视觉微调");
    ok(!actHtml.includes("Bob 语音基线"), "活跃筛选应隐藏无在跑且无告警的项目");
    has(actHtml, "匹配 1 / 2");
    run(ADM, 'otherProjsAct("filter", {v: "all"});');
    has(el(ADM, "drwp").innerHTML, "Bob 语音基线");

    // 排障优先排序：存在告警/在跑项目的成员分组靠前，组内告警 > 在跑 > 等待 > 空闲
    const rankItems = [
      {id: "proj-z-idle", title: "Z 空闲项目", owner: "zoe", state: "空闲", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-a-idle", title: "A 空闲", owner: "alan", state: "空闲", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-a-run", title: "A 在跑", owner: "alan", state: "在跑", alerts: 0, running: 1, readonly: true, archived: false},
      {id: "proj-m-wait", title: "M 等待", owner: "mia", state: "等待", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-m-alert", title: "M 告警", owner: "mia", state: "空闲", alerts: 2, running: 0, readonly: true, archived: false},
      {id: "proj-a-wait", title: "A 等待", owner: "alan", state: "等待", alerts: 0, running: 0, readonly: true, archived: false},
    ];
    const ADM2 = accCtx(all, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM2, `OTHER_PROJS.items = ${JSON.stringify(rankItems)}; OTHER_PROJS.loaded = true;`);
    const rankDrw = page(ADM2, "#/other-projects");
    const ownerPos = ["mia", "alan", "zoe"].map(k => rankDrw.indexOf(`data-otherp-owner="${k}"`));
    ok(ownerPos[0] >= 0 && ownerPos[0] < ownerPos[1] && ownerPos[1] < ownerPos[2], "告警与在跑成员分组必须排在空闲分组前");
    const miaOrder = ["proj-m-alert", "proj-m-wait"].map(k => rankDrw.indexOf(`data-otherp-id="${k}"`));
    ok(miaOrder[0] >= 0 && miaOrder[0] < miaOrder[1], "组内有告警项目应排在等待前");
    const alanOrder = ["proj-a-run", "proj-a-wait", "proj-a-idle"].map(k => rankDrw.indexOf(`data-otherp-id="${k}"`));
    ok(alanOrder[0] >= 0 && alanOrder[0] < alanOrder[1] && alanOrder[1] < alanOrder[2], "组内应按在跑 > 等待 > 空闲排序");
    has(rankDrw, "1 告警 · 共 2");
    has(rankDrw, "1 在跑 · 共 3");
    has(rankDrw, "共 1");
    has(rankDrw, "otherp-st is-idle");
    clean(rankDrw, "他人项目抽屉排序视图");

    // 他人项目只从列表取得告警数，空闲但有告警的项目也属于活跃项目。
    run(ADM2, 'otherProjsAct("filter", {v: "active"});');
    const activeRows = el(ADM2, "drwp").innerHTML;
    has(activeRows, 'data-otherp-id="proj-m-alert"');
    has(activeRows, 'data-otherp-id="proj-a-run"');
    has(activeRows, "匹配 2 / 6");
    run(ADM2, 'otherProjsAct("filter", {v: "all"});');

    // 关键词搜索与清空/重置
    run(ADM, 'otherProjsInput({value: "语音"});');
    const filtered = el(ADM, "drwp").innerHTML;
    has(filtered, "Bob 语音基线");
    ok(!filtered.includes("Amy 视觉微调"), "关键词搜索应实时过滤他人项目抽屉");
    run(ADM, 'otherProjsAct("clear");');
    has(el(ADM, "drwp").innerHTML, "Amy 视觉微调");
    run(ADM, 'otherProjsInput({value: "不存在的项目"});');
    has(el(ADM, "drwp").innerHTML, 'data-otherp="reset"');
    run(ADM, 'otherProjsAct("reset");');
    has(el(ADM, "drwp").innerHTML, "Amy 视觉微调");
    has(el(ADM, "drwp").innerHTML, "2 个项目");
    run(ADM2, 'otherProjsInput({value: "不存在"}); otherProjsAct("filter", {v: "active"});');
    has(el(ADM2, "drwp").innerHTML, 'data-otherp="reset"');
    run(ADM2, 'otherProjsAct("reset");');
    has(el(ADM2, "drwp").innerHTML, "Z 空闲项目");

    // 他人项目管理抽屉：保留更改归属，隐藏归档与常规写操作
    const mDrw = page(ADM, "#/p/proj-amy/manage");
    has(mDrw, "amy · 他人项目 · 只读排障");
    has(mDrw, 'data-pj="owner"');
    ok(!mDrw.includes('data-pj="a"'), "他人项目不得显示归档按钮");
    ok(!mDrw.includes('data-cfb="save"'), "他人项目不得显示保存配置按钮");
    ok(!run(ADM, 'canWrite("proj-amy")'), "管理员对他人项目 canWrite 必须为 false");
    ok(!run(ADM, 'canWeight("proj-amy")'), "管理员对他人项目 canWeight 必须为 false");

    // 已归档他人项目：隐藏恢复，保留管理员永久删除
    const aDrw = page(ADM, "#/archived");
    has(aDrw, "Amy 归档实验");
    ok(aDrw.includes('data-pj="d" data-p="proj-other-arch"'), "已归档他人项目应保留管理员永久删除按钮");
    ok(!aDrw.includes('data-pj="r" data-p="proj-other-arch"'), "已归档他人项目不得显示恢复按钮");
  });

  t("auth_scope", "他人项目抽屉成员头像复用全站唯一组件，覆盖自定义头像、无头像配色兜底、防碰撞与未认领占位", () => {
    const {all} = makeAllSnap();
    const avAll = JSON.parse(JSON.stringify(all));
    avAll.avatars = {
      users: {amy: "aa11bb22"},
      people: {Carol: ["carol_u", "cc3344"], Alice: ["bob", "bb9988"]},
    };
    avAll.person_colors = {...(avAll.person_colors || {}), amy: "#378ADD", bob: "#1D9E75", alice: "#D85A30", Carol: "#7F77DD"};
    avAll.accounts = [
      {name: "amy", person: "Amy", role: "user"},
      {name: "bob", person: null, role: "user"},
      {name: "alice", person: null, role: "user"},
      {name: "boss", person: null, role: "admin"},
    ];
    const items = [
      {id: "proj-amy", title: "Amy 项目", owner: "amy", state: "在跑", alerts: 0, running: 1, readonly: true, archived: false},
      {id: "proj-bob", title: "Bob 项目", owner: "bob", state: "空闲", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-alice", title: "Alice 项目", owner: "alice", state: "等待", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-carol", title: "Carol 项目", owner: "Carol", state: "空闲", alerts: 0, running: 0, readonly: true, archived: false},
      {id: "proj-unowned", title: "无主项目", owner: null, state: "空闲", alerts: 0, running: 0, readonly: true, archived: false},
    ];
    const ADM = accCtx(avAll, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM, `OTHER_PROJS.items = ${JSON.stringify(items)}; OTHER_PROJS.loaded = true;`);
    const drw = page(ADM, "#/other-projects");
    const grpOf = key => {
      const i = drw.indexOf(`data-otherp-owner="${key}"`);
      ok(i >= 0, `应渲染分组 ${key}`);
      const j = drw.indexOf('data-otherp-owner="', i + 1);
      return j >= 0 ? drw.slice(i, j) : drw.slice(i);
    };

    const gAmy = grpOf("amy");
    has(gAmy, 'class="fav otherp-av has-av"');
    has(gAmy, 'style="--pc:#378ADD"');
    has(gAmy, '<img class="av-img" src="api/avatar/amy?v=aa11bb22"');
    has(gAmy, 'data-avfb="AM"');

    const gBob = grpOf("bob");
    has(gBob, 'class="fav otherp-av"');
    has(gBob, 'style="--pc:#1D9E75"');
    ok(!gBob.includes("has-av") && !gBob.includes("<img"), "无自定义头像成员不应渲染图片");
    has(gBob, ">BO</span>");

    const gAlice = grpOf("alice");
    has(gAlice, 'class="fav otherp-av"');
    has(gAlice, 'style="--pc:#D85A30"');
    ok(!gAlice.includes("has-av") && !gAlice.includes("api/avatar/bob"), "已登记的无头像账号 alice 不得误撞同名人员 Alice->bob");
    has(gAlice, ">AL</span>");

    const gCarol = grpOf("Carol");
    has(gCarol, 'class="fav otherp-av has-av"');
    has(gCarol, 'style="--pc:#7F77DD"');
    has(gCarol, '<img class="av-img" src="api/avatar/carol_u?v=cc3344"');
    has(gCarol, 'data-avfb="CA"');

    const gUnowned = grpOf("__unowned__");
    has(gUnowned, 'class="otherp-av is-unowned"');
    ok(!gUnowned.includes("has-av") && !gUnowned.includes("api/avatar/") && !gUnowned.includes("--pc:") && !gUnowned.includes('class="fav'), "未认领分组不得误套成员头像或人员配色");
    clean(drw, "他人项目抽屉头像视图");
  });

  t("auth_scope", "独立项目页 /p/<id>/ 只读提示与隐藏写按钮，以及接入个人机透明告知文案", () => {
    const PG = pjCtx(PJ_RO, ctx.EVN, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const pHtml = app(PG);
    has(pHtml, "amy · 他人项目 · 只读排障");
    has(pHtml, 'data-proj-ro="1"');
    ok(!pHtml.includes("data-now"), "只读项目页不得显示立即采集按钮");
    ok(!pHtml.includes("data-esc-resolve"), "只读项目页不得显示人工待办已处理按钮");
    ok(pHtml.includes("#/p/proj-amy/manage"), "管理员在只读项目页仍应保留管理抽屉链接（用于更改归属）");

    const ADM = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const extDrw = page(ADM, "#/ext/new");
    has(extDrw, "同组同学间互不可见项目与任务明细；实验室管理员可按需只读查看运行状态与日志以协助排障，但无法操控你的个人主机，也无法查看你的个人账号凭据。");
  });

  t("auth_scope", "记录页支持管理员范围切换与项目筛选参数", () => {
    const ADM = accCtx(OV, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    const lHtml = page(ADM, "#/log?project=proj-amy&scope=all");
    has(lHtml, 'data-lg="scope"');
    has(lHtml, 'data-k="project"');
    has(lHtml, 'data-k="scope"');
  });

  t("auth_scope", "普通用户查看公共池/公共主机/共享个人机/共享 Colab 池/只读项目零排障只读提示且仍无管理写权 (#1816)", () => {
    const snap = JSON.parse(JSON.stringify(OV));
    const pubPool = snap.pool.pools[0];
    pubPool.owner = null;
    pubPool.can_manage = false;
    pubPool.readonly = true;

    const pubHost = JSON.parse(JSON.stringify(snap.hosts[0]));
    pubHost.id = "pub-ro-01";
    pubHost.label = "公共算力机";
    pubHost.owner = null;
    pubHost.standalone = false;
    pubHost.can_manage = false;
    pubHost.readonly = true;
    pubHost.maintenance = {state: "draining", reason: "例行升级", pause_until: snap.generated + 3600};

    const sharedPersonal = JSON.parse(JSON.stringify(OV._auth_scope_all.hosts[0]));
    sharedPersonal.id = "pc-bob-shared";
    sharedPersonal.label = "Bob 共享工作站";
    sharedPersonal.owner = "bob";
    sharedPersonal.host_kind = "owner_shared";
    sharedPersonal.can_manage = false;
    sharedPersonal.readonly = true;
    sharedPersonal.caps = {...sharedPersonal.caps, tenancy: "owner_shared"};

    const namelessPersonal = JSON.parse(JSON.stringify(sharedPersonal));
    namelessPersonal.id = "pc-noname-shared";
    namelessPersonal.label = "无名共享机";
    namelessPersonal.owner = "";

    snap.hosts = [pubHost, sharedPersonal, namelessPersonal];
    snap.colab_pools = [{
      pool_id: "colab:owner", owner: "owner", label: "共享 Colab 池",
      members: ["owner", "amy"], is_owner: false, can_manage: false, readonly: true,
      max_parallel: 2, balance: 50.0, rate: 1.0,
      active: 0, waiting_total: 0, waiting: [], warm_cards: [],
      provider_online: true, provider_info: {online: true},
      grab_summary: {submitting: 0, waiting: 0}, grab_progress: {active: false, tasks: []},
      updated: snap.generated - 30,
    }];
    const roProj = snap.projects[0];
    roProj.owner = "owner";
    roProj.can_manage = false;
    roProj.readonly = true;

    const noAdminRoText = (html, label) => {
      for (const bad of ["data-pool-ro", "data-pool-ro-note", "data-host-ro", "data-proj-ro", "data-colab-ro", "data-colab-ro-note", "他人私有池", "排障只读", "只读排障", "他人个人主机"]) {
        ok(!html.includes(bad), `${label} 对普通用户不得出现 ${bad}`);
      }
    };

    const uMe = {...USER_ME, name: "amy", admin: false, account: true, write: true, own: [], hosts: ["pub-ro-01", "pc-bob-shared", "pc-noname-shared"], pools: [pubPool.host_id]};
    const USR = accCtx(snap, uMe, "#/pool");

    // 1) 公共算力池（含显式 readonly:true 与缺省 readonly 两种情况）
    const pHtml = page(USR, `#/pool/public/${encodeURIComponent(pubPool.id)}`);
    noAdminRoText(pHtml, "普通用户公共算力池");
    ok(!pHtml.includes(`#/pool/edit/${pubPool.id}`), "普通用户公共算力池不得出现编辑按钮");
    ok(!run(USR, `canPoolManage(D.pool.pools[0])`), "普通用户 canPoolManage 必须为 false");
    const pDrw = page(USR, `#/pool/edit/${encodeURIComponent(pubPool.id)}`);
    noAdminRoText(pDrw, "普通用户直达算力池编辑路由");
    const pDrwDirect = run(USR, `poolDrawer(${JSON.stringify(pubPool.id)})`);
    noAdminRoText(pDrwDirect, "普通用户直调 poolDrawer");
    has(pDrwDirect, "仅管理员");

    const snapOmit = JSON.parse(JSON.stringify(snap));
    delete snapOmit.pool.pools[0].can_manage;
    delete snapOmit.pool.pools[0].readonly;
    const USR_OMIT = accCtx(snapOmit, uMe, "#/pool");
    noAdminRoText(page(USR_OMIT, `#/pool/public/${encodeURIComponent(pubPool.id)}`), "普通用户公共算力池（缺省 readonly 字段）");

    // 2) 公共主机与被共享个人主机（列表卡片、抽屉、独立主机页）
    const hWall = page(USR, "#/hosts");
    noAdminRoText(hWall, "普通用户主机页卡片");
    has(hWall, "个人 · bob", "被共享个人机应保留归属人徽标");
    ok(!hWall.includes('data-wstart="pc-bob-shared"'), "普通用户不得对被共享个人机显示启动 worker");
    ok(!hWall.includes('data-wstart="pub-ro-01"'), "普通用户不得对公共主机显示启动 worker");

    for (const hid of ["pub-ro-01", "pc-bob-shared", "pc-noname-shared"]) {
      const drwHtml = page(USR, `#/host-drw/${hid}`);
      const pageHtml = page(USR, `#/host/${hid}`);
      noAdminRoText(drwHtml, `普通用户主机抽屉 ${hid}`);
      noAdminRoText(pageHtml, `普通用户独立主机页 ${hid}`);
      for (const badAct of [`data-wstart="${hid}"`, 'data-swk="open-stop"', `#/ext/${hid}`, `#/ext/share/${hid}`, "data-hmaint-pop=", 'data-reg="adopt"', 'data-wclean="open"']) {
        ok(!drwHtml.includes(badAct) && !pageHtml.includes(badAct), `普通用户 ${hid} 不得包含管理写按钮 ${badAct}`);
      }
      if (hid === "pub-ro-01") {
        has(drwHtml, 'data-maint-banner="draining"', "公共主机维护横幅（只读）对普通用户应正常可见");
      }
      if (hid === "pc-bob-shared") {
        has(drwHtml, "个人 · bob", "被共享个人机抽屉应保留归属人徽标");
      }
    }

    // 3) 共享 Colab 池（即使携带 readonly:true 且缺省 role，普通用户也绝不进入管理员观察者态）
    ok(!run(USR, 'colabIsObserver(D.colab_pools[0])'), "普通用户 colabIsObserver 必须为 false");
    ok(!run(USR, 'colabCanOwnerAct(D.colab_pools[0])'), "普通用户 colabCanOwnerAct 必须为 false");
    ok(!run(USR, 'colabCanManageWeights(D.colab_pools[0])'), "普通用户 colabCanManageWeights 必须为 false");
    ok(!run(USR, 'colabCanEdit("colab:owner")'), "普通用户 colabCanEdit 必须为 false");
    const cHtml = page(USR, "#/colab/shared/colab%3Aowner");
    noAdminRoText(cHtml, "普通用户共享 Colab 池");
    const cEd = page(USR, "#/colab/edit/colab%3Aowner");
    noAdminRoText(cEd, "普通用户 Colab 池设置抽屉");
    const cGr = page(USR, "#/colab/grab/colab%3Aowner");
    noAdminRoText(cGr, "普通用户 Colab 池抢卡抽屉");
    run(USR, 'CGRAB = {pid: "colab:owner", loading: false, busy: false, err: null, note: null, data: {is_owner: false, can_manage: false, readonly: true, grab: {tasks: [], history: []}}, cfg: {targets: []}};');
    noAdminRoText(page(USR, "#/colab/grab/colab%3Aowner"), "普通用户 Colab 抢卡抽屉（响应含 readonly:true）");

    // 4) 只读项目（工作台顶栏、管理抽屉、独立项目页）
    page(USR, `#/p/${roProj.id}`);
    noAdminRoText(el(USR, "top").innerHTML, "普通用户只读项目顶栏");
    const prjDrw = page(USR, `#/p/${roProj.id}/manage`);
    noAdminRoText(prjDrw, "普通用户只读项目管理抽屉");
    ok(!prjDrw.includes('data-pj="a"'), "普通用户只读项目不得显示归档按钮");
    ok(!run(USR, `canWrite(${JSON.stringify(roProj.id)})`), "普通用户只读项目 canWrite 必须为 false");

    const PG_USR = pjCtx({...PJ_RO, id: roProj.id, owner: "owner", can_manage: false, readonly: true}, ctx.EVN);
    run(PG_USR, `ME = ${JSON.stringify(uMe)}; render();`);
    const pgHtml = app(PG_USR);
    noAdminRoText(pgHtml, "普通用户独立项目页");
    ok(!pgHtml.includes("data-now"), "普通用户独立只读项目页不得显示立即采集按钮");
    ok(!pgHtml.includes(`#/p/${roProj.id}/manage`), "普通用户独立只读项目页不得显示管理抽屉链接");
  });
};
