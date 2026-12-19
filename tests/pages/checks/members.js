// 共享主机与共有池的成员身份一致性检查：显式管理员只渲染一行、查无此人的成员不计权重、候选读取失败不误报，以及同类大小写去重。
"use strict";

module.exports = function register(ctx) {
  const {t, ta, ok, has, clean, run, page, el, accCtx, mkCtx, ovSrc, OV, ADMIN_ME, RR} = ctx;
  const count = (s, sub) => s.split(sub).length - 1;
  const tick = () => new Promise(r => setTimeout(r, 10));
  const POOL_OPTS = {
    pools: [{id: "shared", label: "共有算力池", hosts: ["srv-a"], members: ["alice", "bob", "boss", "ghost"], member_weights: {alice: 2}, exclusive: false}],
    hosts: [{id: "srv-a", label: "srv-a", worker_home: "/root/data1/labmon", gpus: 4, eligible: true, pool_id: "shared"}],
    fleet_servers: [],
    users: [{name: "alice", fleet_person: "甲"}, {name: "bob", fleet_person: "乙"}],
    admins: [{name: "boss", fleet_person: "丙"}],
    error: null,
  };
  function poolCtx(fail) {
    const A = accCtx(OV, ADMIN_ME);
    run(A, "POSTED = []; collectNow = () => {};");
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve(fail.on ? {ok: false, status: 500, json: async () => ({error: "HTTP 500"})} : {ok: true, json: async () => POOL_OPTS});
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({msg: "已保存"})});
    };
    return A;
  }

  ta("overview", "共有池：显式管理员只占一行、查无此人的成员不计入权重条与预计卡数，移除管理员权重保留显式授权", async () => {
    const A = poolCtx({on: false});
    page(A, "#/pool/edit/shared");
    await tick();
    const h = el(A, "drwp").innerHTML;
    clean(h, "共有池成员身份");
    ok(count(h, 'data-plf="member" data-v="boss"') === 1, "显式管理员只能渲染一行勾选");
    ok(count(h, "账号不存在") === 1, "只有查无此人的 ghost 标账号不存在");
    ok(!h.includes('data-pw-share="ghost"'), "查无此人的成员不进权重条");
    has(h, "约 2.0 卡", "alice ×2 / 总权重 4（alice、bob、boss）应约 2.0 卡");
    run(A, 'poolAct("pwaddadm", {v: "boss"}); poolAct("pwu", {v: "boss"}); poolAct("pwrmadm", {v: "boss"})');
    ok(run(A, 'PM.form.members.has("boss") && !("boss" in PM.form.weights)'), "移除管理员权重只删权重，保留显式成员");
    run(A, 'poolInput({dataset: {plf: "allMembers"}, checked: true}, "change")');
    ok(!el(A, "drwp").innerHTML.includes("账号不存在"), "全部普通用户时不再列查无此人的旧成员");
  });

  ta("overview", "共有池：候选读取失败时不误标账号不存在、禁止保存并给重试", async () => {
    const fail = {on: true};
    const A = poolCtx(fail);
    page(A, "#/pool/edit/shared");
    await tick();
    const h = el(A, "drwp").innerHTML;
    ok(!h.includes("账号不存在"), "读取失败不得把成员标成账号不存在");
    has(h, 'data-pl="optsretry"', "读取失败应给重试");
    ok(/data-pl="save"[^>]*disabled/.test(h), "读取失败时保存应禁用");
    await run(A, 'poolAct("save", {})');
    ok(!run(A, "POSTED.length"), "读取失败时不得提交保存");
    fail.on = false;
    await run(A, 'poolAct("optsretry", {})');
    await tick();
    ok(!/data-pl="save"[^>]*disabled/.test(el(A, "drwp").innerHTML), "重试成功后恢复保存");
  });

  function sharedCtx(state) {
    const caps = {source: "hosts", home: ["local", "node"], tenancy: "public", link: "ssh", pool: null};
    const node = {id: "node", label: "固定机", standalone: true, caps, users: ["alice", "BOSS", "ghost"], can_share: true,
      user_activity: {boss: {running: 1, queued: 0, queues: 0}}};
    const snap = {...structuredClone(OV), pool: null, hosts: [node],
      accounts: [{name: "alice", role: "user", person: "甲"}, {name: "boss", role: "admin", person: "丙"}]};
    const fetch = async url => {
      if (url === "api/hosts/external/candidates") {
        if (state.fail) return {ok: false, status: 500, json: async () => ({error: "HTTP 500"})};
        return {ok: true, status: 200, json: async () => ({candidates: [{name: "alice"}, {name: "boss"}, {name: "carol", person: "丁"}]})};
      }
      return {ok: true, status: 200, json: async () => url === "api/hosts" ? {hosts: [node]} : snap};
    };
    const C = mkCtx(ovSrc, snap, {filename: "overview.js", me: ADMIN_ME, live: true, fetch});
    C.RR = RR;
    return C;
  }

  ta("overview", "共享主机：显式管理员不报账号不存在且只一行，新开通账号不被快照遮蔽，公共主机撤权预览排除管理员", async () => {
    const C = sharedCtx({fail: false});
    page(C, "#/pool/shared/edit/node");
    await tick(); await tick();
    const h = el(C, "drwp").innerHTML;
    clean(h, "共享主机成员身份");
    ok(count(h, "账号不存在") === 1, "只有 ghost 标账号不存在：" + count(h, "账号不存在"));
    ok(count(h, 'data-extf="ext_mem" data-v="boss"') === 1, "显式管理员只渲染一行");
    has(h, "管理员");
    has(h, 'data-v="carol"', "快照未含的新账号应从实时候选补进来");
    ok(!h.includes('data-pw-share="ghost"'), "查无此人的成员不进权重条");
    const rev = run(C, 'extRevokedInfo({...EXT, form: {...EXT.form, users: ["alice"]}})');
    ok(JSON.stringify(rev.revoked) === '["ghost"]' && !rev.running, "公共主机撤权预览应排除管理员：" + JSON.stringify(rev));
    const revP = run(C, 'extRevokedInfo({...EXT, form: {...EXT.form, host_mode: "personal", owner: "alice", users: []}})');
    ok(revP.revoked.includes("BOSS") && revP.running === 1, "个人主机共享给管理员时按实际授权算：" + JSON.stringify(revP));
    run(C, 'extSegAct("user_scope", "all")');
    ok(!el(C, "drwp").innerHTML.includes("账号不存在"), "全员开放时不再列查无此人的旧成员");
  });

  ta("overview", "共享主机：候选读取失败时提示重试且不误标账号不存在", async () => {
    const C = sharedCtx({fail: true});
    page(C, "#/pool/shared/edit/node");
    await tick(); await tick();
    const h = el(C, "drwp").innerHTML;
    ok(!h.includes("账号不存在"), "候选读取失败不得误标账号不存在");
    has(h, "加载成员列表失败"); has(h, 'data-upick-act="reload"');
  });

  t("overview", "个人主机共享选择器标出查无此人的已选账号，候选失败时不标", () => {
    const A = accCtx(OV, ADMIN_ME);
    const html = run(A, 'D.share_candidates = [{name: "alice"}]; userPickerChipsHtml({key: "users", selected: ["ALICE", "ghost"]})');
    ok(count(html, "账号不存在") === 1 && /data-u="ghost"[\s\S]*账号不存在/.test(html), "已选但查无此人的账号应标出");
    ok(!run(A, 'EXT_CANDS.err = "HTTP 500"; userPickerChipsHtml({key: "users", selected: ["ghost"]})').includes("账号不存在"), "候选失败时不标");
  });

  t("overview", "大小写变体：共享人数、项目归属、通知筛选与 Colab 成员权重按小写账号去重", () => {
    const A = accCtx(OV, ADMIN_ME);
    const h = {id: "n1", caps: {source: "hosts", home: ["local", "n1"], tenancy: "public", link: "ssh", pool: null}};
    has(run(A, `hostSharingSummary(${JSON.stringify(h)}, {users: ["alice", "ALICE", "bob"]})`), "开放给 2 人");
    ok(run(A, 'acctPerson("ALICE", {users: [{name: "alice", fleet_person: "甲"}]})') === "甲", "项目归属按小写匹配账号");
    const rows = run(A, 'colabWeightRows({form: {weights: {alice: "3"}}, activeMembers: ["ALICE"]}, {}, "boss").rows');
    ok(rows.find(r => r.user === "ALICE")?.weight === 3, "Colab 成员权重按小写键读取：" + JSON.stringify(rows));
    run(A, 'D.accounts = [{name: "alice", person: "甲", role: "user"}]');
    page(A, "#/log?cat=notify&to=ALICE");
    run(A, 'POP = {k: "menu:fm:lg:to", id: ""}; render(false)');
    const log = el(A, "top").innerHTML + el(A, "view").innerHTML;
    has(log, "alice（甲）");
    ok(!/>ALICE</.test(log), "大小写变体不应形成重复的成员筛选项");
  });
};
