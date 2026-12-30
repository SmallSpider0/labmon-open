// #1843 PR-2：运维代操作独立抽屉、顶栏入口门禁、联合缩减提示、不确定态防重试、时间线单点、记录页与双语回归
"use strict";

module.exports = function register(ctx) {
  const {t, ta, ok, has, run, el, ovCtx, accCtx, pjCtx, page, app, fs, path, ADMIN_ME, USER_ME, PUB_ME, J, clean} = ctx;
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
    const emptyHtml = el(aEmpty, "drwp").innerHTML;
    has(emptyHtml, "没有可代为重跑的失败任务");
    has(emptyHtml, 'class="card empty"', "运维代操作抽屉空态必须使用 .card.empty 卡片容器");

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

    // 5) 400 参数校验拒绝（无 operation_id）：不锁不确定态，保留表单与预览，可修正后生成新 operation_id 重提
    let tryN = 0;
    const fBad = makeFetch((u, m, b) => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-bad", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") {
        tryN += 1;
        if (tryN === 1) return {status: 400, body: {error: "原因须为 4–200 字的单行文字，请勿填写凭据"}};
        return {status: 200, body: {operation_id: b.operation_id, result: "succeeded", ok: true, maybe: false, notification: "sent", wake: "sent", before: "failed", after: "queued"}};
      }
      return {status: 404, body: {}};
    });
    const aBad = makeAdm(); aBad.fetch = fBad.fn;
    page(aBad, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(aBad, 'maintAct("preview");'); await flush(); await flush();
    run(aBad, 'MAINT.reason = "误写 token 说明"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    const badHtml = el(aBad, "drwp").innerHTML;
    ok(run(aBad, 'MAINT.submitUncertain === false && MAINT.operationId === "" && MAINT.preview !== null && MAINT.receipt === null'), "400 参数拒绝不得锁进不确定态或残留操作编号");
    has(badHtml, 'id="maint-reason"');
    has(badHtml, 'data-maint="submit"');
    has(badHtml, "请勿填写凭据");
    ok(!badHtml.includes('data-maint-uncertain="1"'), "400 参数拒绝不得显示不确定态警示");
    run(aBad, 'MAINT.reason = "已核对节点日志并重启"; maintAct("submit");');
    await flush(); await flush();
    const retryCalls = fBad.calls.filter(c => c.url === "api/maintenance/retry");
    ok(retryCalls.length === 2 && retryCalls[0].body.operation_id !== retryCalls[1].body.operation_id, "修正后重新提交必须生成全新 operation_id");
    has(el(aBad, "drwp").innerHTML, "已重排队");

    // 6) 409 in_progress 与网络抛出 TypeError 仍严格锁进不确定态且禁重试
    for (const mode of ["in_progress", "net_throw", "audit_503"]) {
      const fMode = makeFetch((u, m, b) => {
        if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
        if (u.includes("snapshot.json")) return {body: PJ_M};
        if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-" + mode, expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
        if (u === "api/maintenance/retry") {
          if (mode === "in_progress") return {status: 409, body: {operation_id: b.operation_id, result: "in_progress", ok: false, maybe: true, error_code: "in_progress", error: "操作正在执行，请稍后查单"}};
          if (mode === "audit_503") return {status: 503, body: {operation_id: b.operation_id, result: "rejected", ok: false, maybe: false, error_code: "audit_unavailable", error: "运维审计不可用，未执行"}};
          return {throwErr: new TypeError("network down")};
        }
        return {status: 404, body: {}};
      });
      const am = makeAdm(); am.fetch = fMode.fn;
      page(am, "#/p/proj-amy/maintenance");
      await flush(); await flush(); await flush();
      run(am, 'maintAct("preview");'); await flush(); await flush();
      run(am, 'MAINT.reason = "边界状态验证"; MAINT.confirmed = true; maintAct("submit");');
      await flush(); await flush();
      if (mode === "audit_503") {
        ok(run(am, "MAINT.submitUncertain === false"), "503 audit_unavailable 明确未执行，不应误锁不确定态");
        has(el(am, "drwp").innerHTML, "运维审计不可用");
      } else {
        ok(run(am, "MAINT.submitUncertain === true && !!MAINT.operationId"), `${mode} 必须锁进不确定态并保留操作编号`);
        ok(!el(am, "drwp").innerHTML.includes('data-maint="submit"'), `${mode} 严禁展示重试按钮`);
      }
    }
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
    const logHtml = run(adm, 'recList(RR)');
    has(logHtml, "运维代操作");
    has(logHtml, "op-maint-demo-0001");
    has(logHtml, "op-maint-demo-0002");
    ok(!logHtml.includes("×2"), "两条不同 operation_id 的代操作记录不得合并为 ×2");
    clean(logHtml, "记录页运维代操作");
  });

  t("maintenance", "代终止回执区分处置，时间线和记录页不宣称已退出或已重排队", () => {
    for (const en of [false, true]) {
      const pg = pjCtx(PJ_M, EV_M, LAN_MAINT_ME), adm = makeAdm();
      const rows = [false, true].map((requeue, i) => ({kind: "project_maintenance", t: 1800000000 + i,
        action: "kill", actual_host: "nodeA", job: "task", actor: "operator", project: "demo", reason: "check disk",
        result: "succeeded", before: "running", after: "kill_requested", operation_id: "kill-demo-" + i, requeue}));
      if (en) for (const ctx of [pg, adm]) run(ctx, 'setLangPref("en");');
      pg.opsRows = adm.opsRows = rows;
      const tips = run(pg, 'projectMaintenanceMarks({global_events: opsRows}).map(x => x.tip).join(" ")');
      const html = run(adm, 'recList(opsRows)');
      for (const text of [tips, html]) {
        has(text, "nodeA");
        has(text, en ? "without requeueing" : "不重排");
        has(text, en ? "Termination and requeue request accepted" : "终止并重排请求已受理");
        ok(!/已重排队|已退出|Requeued|exited|Admin retry/.test(text), "代终止被误标为重跑或已退出");
        if (en) ok(!HAN.test(text), "代终止英文回执残留中文");
      }
    }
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

  t("maintenance", "抽屉空态与 .card.empty 留白不贴边回归（#1897）", () => {
    const css = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    const emptyIdx = css.search(/^\.empty\s*\{/m);
    const cardEmptyMatch = css.match(/^\.card\.empty\s*\{([^}]*)\}/m);
    ok(emptyIdx >= 0 && cardEmptyMatch, "overview.css 必须定义 .empty 与权重更高的 .card.empty");
    ok(cardEmptyMatch.index > emptyIdx, ".card.empty 必须排在 .empty 之后防止被覆盖");
    const padMatch = cardEmptyMatch[1].match(/padding:\s*([0-9.]+)px\s+([0-9.]+)px/);
    ok(padMatch && Number(padMatch[1]) >= 10 && Number(padMatch[2]) >= 12, `.card.empty 必须有舒适的上下左右内边距，实际：${cardEmptyMatch[1]}`);
    has(css, ".card.empty > .rn-err:first-child { margin-top: 0; }", ".card.empty 首行 .rn-err 应清零上边距");
    has(css, ".card.empty > .rn-err + .btn { margin-top: 8px; }", ".card.empty 内 .rn-err 与按钮间应保留间距");

    const scopeMatch = css.match(/^\.maint-scope\s*\{([^}]*)\}/m);
    ok(scopeMatch, "overview.css 必须定义 .maint-scope");
    const scopePad = scopeMatch[1].match(/padding:\s*([0-9.]+)px\s+([0-9.]+)px/);
    ok(scopePad && Number(scopePad[2]) === Number(padMatch[2]), `.maint-scope 左右内边距应与 .card.empty 对齐（${padMatch[2]}px），实际：${scopeMatch[1]}`);
    has(scopeMatch[1], "border-radius: 10px;", ".maint-scope 圆角应与 .card.empty 一致");

    const smBlocks = css.match(/@media\s*\(max-width:\s*640px\)\s*\{[\s\S]*?\n\}/g) || [];
    const smSingle = css.match(/@media\s*\(max-width:\s*640px\)\s*\{\s*\.card\.empty\s*\{\s*padding:\s*([0-9.]+)px\s+([0-9.]+)px;\s*\}\s*\}/);
    ok(smSingle && Number(smSingle[1]) >= 10 && Number(smSingle[2]) >= 12, "窄屏 .card.empty 应保持舒适的上下左右内边距");
    ok(smBlocks.some(b => b.includes(`.maint-scope { padding: `) && b.includes(` ${smSingle[2]}px;`)), "窄屏 .maint-scope 左右内边距应与 .card.empty 对齐");

    const jsDir = path.join(__dirname, "../../../labmon/overview_js");
    for (const f of fs.readdirSync(jsDir).filter(x => x.endsWith(".js")).sort()) {
      const src = fs.readFileSync(path.join(jsDir, f), "utf8");
      ok(!/<div class="db">\s*(?:\$\{[^}]*\?\s*)?<div class="empty">/.test(src), `${f} 抽屉 .db 内不得直接放裸 <div class="empty">，应统一用 <div class="card empty">`);
    }
    const fleetSrc = fs.readFileSync(path.join(jsDir, "fleet.js"), "utf8");
    ok(!/<div class="db">[^\n]*<div class="card"><div class="empty">/.test(fleetSrc), "fleet.js 抽屉 .db 内应直接使用 <div class=\"card empty\">");
    const accSrc = fs.readFileSync(path.join(jsDir, "account.js"), "utf8");
    ok(!/return head \+ `<div class="db">\$\{err \|\|/.test(accSrc), "account.js sharedDrawer 空态不得直接塞裸文本进 .db");
  });

  ta("maintenance", "不确定态自动按 operationId 只读轮询直至终态、遇 404 停手且严禁重发写请求，关抽屉取消定时器", async () => {
    const mkFakeTimers = c => {
      let seq = 0;
      const pollSet = new Set([1500, 3000, 6000]);
      const jobs = new Map();
      const delays = [];
      const cleared = [];
      c.setTimeout = (fn, ms) => {
        const id = ++seq;
        if (pollSet.has(ms)) { delays.push(ms); jobs.set(id, fn); }
        return id;
      };
      c.clearTimeout = id => { if (jobs.delete(id)) cleared.push(id); };
      return {
        delays, cleared,
        pending: () => jobs.size,
        fireNext: () => { const it = jobs.entries().next(); if (it.done) return false; const [id, fn] = it.value; jobs.delete(id); fn(); return true; },
      };
    };
    // 1) 回包 502 后自动轮询：第 1 次查单仍 in_progress，第 2 次 succeeded 自动解不确定态；写请求仅 1 次
    let qn = 0;
    const fAuto = makeFetch((u, m, b) => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-auto", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") return {status: 502, body: {operation_id: b.operation_id, result: "unknown", ok: false, maybe: true}};
      if (u.startsWith("api/maintenance/operations/")) {
        qn += 1;
        const oid = decodeURIComponent(u.split("/").pop());
        if (qn === 1) return {status: 200, body: {operation_id: oid, result: "in_progress", ok: false, maybe: true}};
        return {status: 200, body: {operation_id: oid, result: "succeeded", ok: true, maybe: false, before: "failed", after: "queued", notification: "sent", wake: "sent"}};
      }
      return {status: 404, body: {}};
    });
    const aAuto = makeAdm(); aAuto.fetch = fAuto.fn;
    const tAuto = mkFakeTimers(aAuto);
    page(aAuto, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(aAuto, 'maintAct("preview");'); await flush(); await flush();
    run(aAuto, 'MAINT.reason = "自动查单测试"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    ok(run(aAuto, "MAINT.submitUncertain === true && !!MAINT.statusTimer"), "不确定态应启动自动只读轮询");
    has(el(aAuto, "drwp").innerHTML, "正在自动按原操作编号查询");
    ok(tAuto.delays.join(",") === "1500", `首轮轮询延迟应为 1500ms，实得 ${tAuto.delays}`);
    ok(tAuto.fireNext(), "应存在待发第 1 次查单定时器"); await flush(); await flush();
    ok(run(aAuto, "MAINT.submitUncertain === true && MAINT.statusAutoTries === 1"), "in_progress 后应保持不确定态并排第 2 次");
    ok(tAuto.delays.join(",") === "1500,3000", `第 2 轮轮询延迟应退避至 3000ms，实得 ${tAuto.delays}`);
    ok(tAuto.fireNext(), "应存在待发第 2 次查单定时器"); await flush(); await flush();
    ok(run(aAuto, "MAINT.submitUncertain === false && MAINT.receipt?.result === 'succeeded'"), "自动查单终态后应自动解除不确定态并展示结果");
    ok(tAuto.pending() === 0, "终态后不得遗留定时器");
    ok(fAuto.calls.filter(c => c.url === "api/maintenance/retry").length === 1, "自动轮询严禁重发写请求");
    ok(fAuto.calls.filter(c => c.url.startsWith("api/maintenance/operations/")).length === 2, "应自动完成 2 次只读查单后停手");

    // 2) 查单返回 404 时保持不确定态并停止自动轮询；3) 关抽屉取消待发定时器
    const f404 = makeFetch((u, m, b) => {
      if (u.startsWith("api/me")) return {body: {entry: "lan", maintenance_retry: true}};
      if (u.includes("snapshot.json")) return {body: PJ_M};
      if (u === "api/maintenance/preview") return {body: {ok: true, eligible: true, preview_id: "pv-404", expires_in: 120, actor: "boss", owner: "amy", project: "proj-amy", host: "srv-a", root: "/data/amy/proj-amy", queue: "jobs/q1.txt", job: "amy_failed_s1", status: "failed", effect: "重排队"}};
      if (u === "api/maintenance/retry") return {throwErr: new TypeError("lost")};
      if (u.startsWith("api/maintenance/operations/")) return {status: 404, body: {error: "missing"}};
      return {status: 404, body: {}};
    });
    const a404 = makeAdm(); a404.fetch = f404.fn;
    const t404 = mkFakeTimers(a404);
    page(a404, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(a404, 'maintAct("preview");'); await flush(); await flush();
    run(a404, 'MAINT.reason = "查无记录测试"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    ok(t404.fireNext(), "网络丢包后应排自动查单"); await flush(); await flush();
    ok(run(a404, "MAINT.submitUncertain === true && MAINT.statusAutoDone === true && !MAINT.statusTimer"), "404 必须停轮询且保持不确定态");
    ok(t404.pending() === 0, "404 后不得遗留定时器");
    ok(f404.calls.filter(c => c.url.startsWith("api/maintenance/operations/")).length === 1, "404 后不得继续自动查单");
    ok(f404.calls.filter(c => c.url === "api/maintenance/retry").length === 1, "404 后严禁重提写请求");

    const aClose = makeAdm(); aClose.fetch = f404.fn;
    const tClose = mkFakeTimers(aClose);
    page(aClose, "#/p/proj-amy/maintenance");
    await flush(); await flush(); await flush();
    run(aClose, 'maintAct("preview");'); await flush(); await flush();
    run(aClose, 'MAINT.reason = "关闭抽屉测试"; MAINT.confirmed = true; maintAct("submit");');
    await flush(); await flush();
    ok(tClose.pending() === 1, "提交丢包后应有 1 个待发定时器");
    run(aClose, "maintLeave();");
    ok(tClose.pending() === 0 && tClose.cleared.length === 1, "关闭抽屉必须取消待发轮询定时器");
  });
};
