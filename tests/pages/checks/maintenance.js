// #1843 PR-2：运维代操作独立抽屉、顶栏入口门禁、联合缩减提示、不确定态防重试、时间线单点、记录页与双语回归
"use strict";

module.exports = function register(ctx) {
  const {t, ta, ok, has, run, el, ovCtx, accCtx, pjCtx, page, app, ADMIN_ME, USER_ME, PUB_ME, J, clean} = ctx;
  const OV = J("overview_auth_scope.json");
  const PJ_M = J("project_maintenance_ro.json");
  const EV_M = J("events_maintenance.json");
  const RR_M = J("records_maintenance.json");
  const HAN = /[\u4e00-\u9fff]/;

  const LAN_MAINT_ME = {...ADMIN_ME, name: "boss", entry: "lan", account: true, write: true, ops: true, maintenance_retry: true};
  const OTHER_ITEMS = [{id: "proj-amy", title: "Amy 视觉微调", owner: "amy", state: "在跑", alerts: 1, running: 1, can_manage: false, readonly: true, archived: false}];

  function makeAdm(me = LAN_MAINT_ME, ovData = OV) {
    const O = accCtx(ovData, me);
    O.RR = RR_M;
    run(O, `OTHER_PROJS.items = ${JSON.stringify(OTHER_ITEMS)}; OTHER_PROJS.loaded = true; recs = q => ({rows: RR, gen: D.generated, more: false});`);
    return O;
  }

  function makeFetch(handlers) {
    const calls = [];
    const fn = async (url, opt = {}) => {
      const u = String(url), method = String(opt.method || "GET").toUpperCase();
      const body = typeof opt.body === "string" ? JSON.parse(opt.body) : null;
      calls.push({url: u, method, body});
      const res = await handlers(u, method, body, calls);
      if (res && res.throwErr) throw res.throwErr;
      const status = res?.status ?? 200;
      const text = res?.rawText !== undefined ? res.rawText : JSON.stringify(res?.body ?? {});
      return {ok: status >= 200 && status < 300, status, headers: {get: () => null}, json: async () => JSON.parse(text), text: async () => text};
    };
    return {fn, calls};
  }

  const flush = () => new Promise(r => setTimeout(r, 0));

  t("maintenance", "顶栏入口门禁：仅内网 maintenance_retry 他人活跃项目收敛为更多菜单，其余场景严格隐藏", () => {
    const adm = makeAdm(LAN_MAINT_ME);
    page(adm, "#/p/proj-amy");
    const topOk = el(adm, "top").innerHTML;
    has(topOk, 'data-popmenu="proj-more"');
    has(topOk, "更多");
    run(adm, 'popToggle("menu:proj-more", "proj-amy"); render(false);');
    const menuHtml = el(adm, "top").innerHTML;
    has(menuHtml, 'data-maint-entry="1"');
    has(menuHtml, "#/p/proj-amy/maintenance");
    has(menuHtml, "#/p/proj-amy/manage");
    ok(run(adm, 'canOpenDrawer({drw: {k: "maint", id: "proj-amy"}})'), "内网管理员应允许打开他人活跃项目代操作抽屉");
    ok(!run(adm, 'canOpenDrawer({drw: {k: "maint", id: "proj-a"}})'), "本人项目不得打开代操作抽屉");

    page(adm, "#/p/proj-a");
    ok(!el(adm, "top").innerHTML.includes("data-popmenu=\"proj-more\""), "本人项目不得显示代操作菜单");
    ok(!el(adm, "top").innerHTML.includes("data-maint-entry"), "本人项目不得出现代操作入口");

    const archOv = JSON.parse(JSON.stringify(OV));
    archOv.archived.push({id: "proj-amy", title: "Amy 归档", owner: "amy", archived: true, readonly: true, can_manage: false});
    const archAdm = makeAdm(LAN_MAINT_ME, archOv);
    page(archAdm, "#/p/proj-amy");
    ok(!el(archAdm, "top").innerHTML.includes("data-popmenu=\"proj-more\""), "归档项目不得显示代操作入口");
    ok(!run(archAdm, 'canOpenDrawer({drw: {k: "maint", id: "proj-amy"}})'), "归档项目不得打开代操作抽屉");

    const pubAdm = makeAdm({...PUB_ME, entry: "public", maintenance_retry: false});
    page(pubAdm, "#/p/proj-amy");
    ok(!el(pubAdm, "top").innerHTML.includes("data-popmenu=\"proj-more\""), "公网管理员不得显示代操作入口");
    ok(!run(pubAdm, 'canOpenDrawer({drw: {k: "maint", id: "proj-amy"}})'), "公网管理员不得打开代操作抽屉");

    const flagOff = makeAdm({...LAN_MAINT_ME, maintenance_retry: false});
    ok(!run(flagOff, 'canOpenDrawer({drw: {k: "maint", id: "proj-amy"}})'), "maintenance_retry=false 不得打开抽屉");

    const standbyOv = JSON.parse(JSON.stringify(OV));
    standbyOv.server = {role: "standby"};
    const sbAdm = makeAdm(LAN_MAINT_ME, standbyOv);
    ok(!run(sbAdm, 'canOpenDrawer({drw: {k: "maint", id: "proj-amy"}})'), "备用看板不得打开代操作抽屉");

    const usr = accCtx(OV, {...USER_ME, name: "amy", admin: false, write: false, maintenance_retry: false});
    ok(!run(usr, 'canOpenDrawer({drw: {k: "maint", id: "proj-a"}})'), "普通用户不得打开代操作抽屉");

    // 独立项目页：日常队列行保持零写操作按钮，不因 maintenance_retry 放开
    const pg = pjCtx(PJ_M, EV_M, LAN_MAINT_ME);
    const pgHtml = app(pg);
    ok(!pgHtml.includes("data-now"), "只读项目页不得显示立即采集");
    ok(!pgHtml.includes("data-esc-resolve"), "只读项目页不得显示待办解决按钮");
    ok(!pgHtml.includes("data-jretry") && !pgHtml.includes("queue/retry"), "普通队列行内不得放开重跑按钮");
  });

  ta("maintenance", "三步抽屉完整闭环：filterMenu 选目标、预检 reduced 提示、默认空未勾、严格请求字段与成功回执", async () => {
    const pvReply = {
      ok: true, eligible: true, preview_id: "pv-0001", expires_in: 120,
      actor: "boss", owner: "amy", action: "retry", project: "proj-amy",
      host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1",
      status: "failed", effect: "重新排队，不修改实验命令。将通知原主人与实验会话。",
      joint_state: "reduced", active_pools: ["pool-east"], joint_hint: "当前仅在剩余有效池运行",
    };
    const {fn, calls} = makeFetch((u, method, body) => {
      if (u.startsWith("api/me?primary=1")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview" && method === "POST") return {body: pvReply};
      if (u === "api/maintenance/retry" && method === "POST") {
        return {body: {
          operation_id: body.operation_id, t: OV.generated, actor: "boss", owner: "amy",
          project: "proj-amy", host: "srv-a", action: "retry", queue: "jobs/q1.txt", job: "amy_failed_s1",
          reason: body.reason, before: "failed", after: "queued", result: "succeeded",
          ok: true, maybe: false, notification: "sent", wake: "sent", retried: ["amy_failed_s1"], retry_seq: 2, state_id: "st-2",
        }};
      }
      return {status: 404, body: {error: "unexpected " + u}};
    });
    const adm = makeAdm();
    adm.fetch = fn;
    page(adm, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();

    const d1 = el(adm, "drwp").innerHTML;
    ok(!d1.includes("<select"), "抽屉不得使用原生 <select>");
    has(d1, "data-fmenu=\"maint:queue\"");
    has(d1, "data-fmenu=\"maint:job\"");
    has(d1, "fm-form");
    ok(!/：：|::|:\s*:/.test(d1), "抽屉 filterMenu 标签不得出现双冒号");
    has(d1, "amy_failed_s1");
    ok(run(adm, 'maintenanceStateLabel("failed")') === "失败", "任务状态 failed 不得与主机维护键碰撞");
    clean(d1, "运维代操作抽屉目标选择");

    run(adm, 'maintAct("preview");');
    await flush(); await flush();
    const pvCall = calls.find(c => c.url === "api/maintenance/preview");
    ok(pvCall && JSON.stringify(Object.keys(pvCall.body).sort()) === JSON.stringify(["action", "host", "job", "jobs", "project", "root"]), "preview 入参必须严格 6 键");
    const d2 = el(adm, "drwp").innerHTML;
    has(d2, 'data-maint-reduced="1"');
    has(d2, "当前仅在剩余有效池运行");
    has(d2, "pool-east");
    has(d2, 'value=""');
    ok(!/id="maint-confirmed"[^>]*checked/.test(d2), "确认框默认必须未勾选");
    ok(/data-maint="submit"[^>]*disabled/.test(d2), "未填原因与未勾选时提交按钮必须禁用");

    // 验证不写浏览器存储
    ok(adm.localStorage.getItem("maint-reason") === null, "reason 不得落入 localStorage");
    run(adm, 'MAINT.reason = "已核对节点日志并重启"; MAINT.confirmed = true; render("keep");');
    run(adm, 'maintAct("submit");');
    await flush(); await flush();
    const subCall = calls.find(c => c.url === "api/maintenance/retry");
    ok(subCall && JSON.stringify(Object.keys(subCall.body).sort()) === JSON.stringify(["confirmed", "operation_id", "preview_id", "reason"]), "retry 入参必须严格 4 键");
    ok(subCall.body.confirmed === true && /^[a-zA-Z0-9_-]{8,96}$/.test(subCall.body.operation_id), "operation_id 格式不合法或未传 confirmed=true");
    const d3 = el(adm, "drwp").innerHTML;
    has(d3, "已重排队");
    has(d3, "已发送");
    has(d3, "st-2");
    clean(d3, "运维代操作成功回执");
  });

  ta("maintenance", "空态、不确定态（unknown/in_progress/网络异常/回执不全）禁一键重试并仅允许查单，以及 stale_preview 清理", async () => {
    // 1) 无失败任务空态
    const emptySnap = JSON.parse(JSON.stringify(PJ_M));
    emptySnap.jobs = emptySnap.jobs.filter(j => j.status !== "failed");
    const fEmpty = makeFetch(u => u.startsWith("api/me") ? {body: {entry: "lan", maintenance_retry: true}} : {body: emptySnap});
    const aEmpty = makeAdm();
    aEmpty.fetch = fEmpty.fn;
    page(aEmpty, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    has(el(aEmpty, "drwp").innerHTML, "没有可代为重跑的失败任务");

    // 2) unknown (502) → 禁重试，只保留原 operation_id + 查询当前状态
    let statusRes = {body: null, status: 200};
    const fUnc = makeFetch((u, method, body) => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-unc", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") {
        statusRes.body = {operation_id: body.operation_id, result: "succeeded", ok: true, maybe: false, notification: "suppressed", wake: "sent", before: "failed", after: "queued"};
        return {status: 502, body: {operation_id: body.operation_id, result: "unknown", ok: false, maybe: true, error: "重跑结果不明"}};
      }
      if (u.startsWith("api/maintenance/operations/")) return statusRes;
      return {status: 404, body: {}};
    });
    const adm = makeAdm();
    adm.fetch = fUnc.fn;
    page(adm, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(adm, 'maintAct("preview");'); await flush(); await flush();
    run(adm, 'MAINT.reason = "排查结果后确认重跑"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    const uHtml = el(adm, "drwp").innerHTML;
    const savedOid = run(adm, "MAINT.operationId");
    has(uHtml, 'data-maint-uncertain="1"');
    has(uHtml, savedOid);
    has(uHtml, 'data-maint="status"');
    ok(!uHtml.includes('data-maint="submit"') && !uHtml.includes('data-maint="preview"'), "不确定态严禁展示预检/提交/重试按钮");
    run(adm, 'maintAct("status");'); await flush(); await flush();
    const afterCheck = el(adm, "drwp").innerHTML;
    has(afterCheck, "已重排队");
    has(afterCheck, "已静音或未配");

    // 3) 网络中断与回执不全同样进入不确定态且不丢原 operation_id
    const fNet = makeFetch(u => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-net", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") return {status: 200, rawText: '{"partial":true}'};
      return {status: 404, body: {}};
    });
    const aNet = makeAdm(); aNet.fetch = fNet.fn;
    page(aNet, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(aNet, 'maintAct("preview");'); await flush(); await flush();
    run(aNet, 'MAINT.reason = "网络测试说明"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    ok(run(aNet, "MAINT.submitUncertain === true && !!MAINT.operationId"), "回执不全必须进入不确定态");
    ok(!el(aNet, "drwp").innerHTML.includes('data-maint="submit"'), "回执不全时严禁展示重试按钮");
    ok(fNet.calls.filter(c => c.url === "api/maintenance/retry").length === 1, "写请求不得自动重试");

    // 4) stale_preview 清理 preview；in_progress 锁定查单
    const fStale = makeFetch((u, m, b) => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-st", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") return {status: 409, body: {operation_id: b.operation_id, result: "rejected", ok: false, maybe: false, error_code: "stale_preview", error: "预览已失效，请重新核对"}};
      return {status: 404, body: {}};
    });
    const aStale = makeAdm(); aStale.fetch = fStale.fn;
    page(aStale, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(aStale, 'maintAct("preview");'); await flush(); await flush();
    run(aStale, 'MAINT.reason = "检查过期清理逻辑"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    ok(run(aStale, "MAINT.preview === null && MAINT.confirmed === false && MAINT.submitUncertain === false"), "stale_preview 必须清除预览并取消勾选");
  });

  t("maintenance", "切目标、切项目、关抽屉清空预览与表单状态", () => {
    const adm = makeAdm();
    const multi = JSON.parse(JSON.stringify(PJ_M));
    multi.jobs.push({id: "amy_failed_s2", lane: multi.lanes[0].id, host: "srv-a", status: "failed", rc: 2});
    run(adm, `MAINT = maintFresh("proj-amy"); MAINT.meChecked = true; MAINT.meOk = true; MAINT.queues = maintExtractQueues(${JSON.stringify(multi)}); MAINT.queueKey = MAINT.queues[0].key; MAINT.jobId = MAINT.queues[0].failed[0].id; MAINT.preview = {preview_id: "pv-x", expires_in: 120}; MAINT.reason = "临时原因说明"; MAINT.confirmed = true;`);
    run(adm, 'maintSelectJob("amy_failed_s2");');
    ok(run(adm, 'MAINT.preview === null && MAINT.reason === "" && MAINT.confirmed === false'), "切任务必须清空预览与表单");
    run(adm, 'MAINT.preview = {preview_id: "pv-y", expires_in: 120}; MAINT.reason = "保留待清"; MAINT.confirmed = true; DKEY = "maint:proj-amy";');
    run(adm, 'leaveDrawer({k: "maint", id: "proj-bob"}, "maint:proj-bob");');
    ok(run(adm, "MAINT === null"), "切项目必须清空 MAINT");
    run(adm, 'MAINT = maintFresh("proj-amy"); DKEY = "maint:proj-amy"; leaveDrawer(null, null, {closing: true});');
    ok(run(adm, "MAINT === null"), "关抽屉必须清空 MAINT");
  });

  t("maintenance", "项目时间线单点标记不按主机重复绘制，记录页复用 evk_project_maintenance 且不合并不同操作", () => {
    const pg = pjCtx(PJ_M, EV_M, LAN_MAINT_ME);
    const tlHtml = el(pg, "tlbox").innerHTML;
    const markCount = (tlHtml.match(/data-maint-mark="/g) || []).length;
    ok(markCount === 2, `时间线应恰有 2 个去重后的代操作单点标记（而非按主机翻倍），实得 ${markCount}`);
    has(tlHtml, "op-maint-demo-0001");
    has(tlHtml, "op-maint-demo-0002");
    has(el(pg, "tlkey").innerHTML, "运维代操作");

    const adm = makeAdm();
    const logHtml = page(adm, "#/log");
    has(logHtml, "运维代操作");
    has(logHtml, "op-maint-demo-0001");
    has(logHtml, "op-maint-demo-0002");
    ok(!logHtml.includes("×2"), "两条不同 operation_id 的代操作记录不得合并为 ×2");
    clean(logHtml, "记录页运维代操作");
  });

  t("maintenance", "英文界面下菜单、抽屉回执、时间线标记与记录页无中文残留", () => {
    const enMe = {...LAN_MAINT_ME, lang: "en", resolved_lang: "en"};
    const adm = makeAdm(enMe);
    run(adm, 'setLangPref("en");');
    page(adm, "#/p/proj-amy");
    run(adm, 'popToggle("menu:proj-more", "proj-amy"); render(false);');
    const menuHtml = el(adm, "top").innerHTML;
    has(menuHtml, "Admin retry");
    ok(!HAN.test(menuHtml.replace(/Amy 视觉微调/g, "")), "英文顶栏菜单存在中文残留：" + menuHtml);

    run(adm, `MAINT = maintFresh("proj-amy"); MAINT.meChecked = true; MAINT.meOk = true; MAINT.queues = maintExtractQueues(${JSON.stringify(PJ_M)}); MAINT.queueKey = MAINT.queues[0].key; MAINT.jobId = "amy_failed_s1"; MAINT.preview = {preview_id: "pv-en", expires_in: 120, actor: "boss", owner: "amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "Requeue only.", joint_state: "reduced", active_pools: ["pool-east"], joint_hint: "当前仅在剩余有效池运行"};`);
    const drwEn = run(adm, 'maintDrawer("proj-amy")').replace(/Amy 视觉微调/g, "");
    has(drwEn, "Currently running only on remaining active pools");
    ok(!/：：|::|:\s*:/.test(drwEn), "英文抽屉 filterMenu 标签不得出现双冒号");
    ok(run(adm, 'maintenanceStateLabel("failed")') === "failed", "英文任务状态 failed 映射错误");
    ok(!HAN.test(drwEn), "英文运维代操作抽屉存在中文残留：" + drwEn);

    const enRec = RR_M.map(x => x.kind === "project_maintenance" ? {...x, reason: "Verified logs after reboot"} : x);
    adm.RR = enRec;
    const recEn = run(adm, 'recList(RR.filter(r => r.kind === "project_maintenance"))').replace(/Amy 视觉微调/g, "");
    has(recEn, "Admin retry");
    has(recEn, "Requeued");
    ok(!HAN.test(recEn), "英文记录页运维代操作行存在中文残留：" + recEn);

    const enEv = JSON.parse(JSON.stringify(EV_M));
    enEv.global_events = enEv.global_events.map(x => ({...x, reason: "Verified logs"}));
    const pgEn = pjCtx(PJ_M, enEv, enMe);
    run(pgEn, 'setLangPref("en"); drawTimeline();');
    const pmTip = run(pgEn, 'projectMaintenanceMarks(EV).map(x => x.tip).join("\\n")');
    has(pmTip, "Admin retry");
    ok(!HAN.test(pmTip), "英文时间线标记提示存在中文残留：" + pmTip);
  });
};
