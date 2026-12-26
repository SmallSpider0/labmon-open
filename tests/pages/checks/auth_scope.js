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
    run(ADM, 'otherProjsInput({value: "语音"});');
    const filtered = el(ADM, "drwp").innerHTML;
    has(filtered, "Bob 语音基线");
    ok(!filtered.includes("Amy 视觉微调"), "关键词搜索应实时过滤他人项目抽屉");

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
};
