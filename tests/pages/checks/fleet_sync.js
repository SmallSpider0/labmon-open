"use strict";

module.exports = function registerFleetSync({t, ok, has, accCtx, run, page, OV, ADMIN_ME}) {
  t("overview", "分页范围只在平台服务器页提示，总览仍显示具体核对异常", () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    const note = "仅核对首页（统计可能不全）";
    run(C, 'OPS = {...fops(), t: D.generated + 1, platform: {t: D.generated, issues: [], partial: true}}');
    let scm = page(C, "#/hosts/scm");
    has(scm, note);
    has(scm, "已登记主机均已核对");
    ok(!scm.includes("都对得上"), "截断时不显示完整核对结论");
    ok(!page(C, "#/").includes("统计可能不全"), "总览只汇总具体核对异常");

    run(C, 'OPS.platform.partial = false');
    scm = page(C, "#/hosts/scm");
    has(scm, "都对得上");
    ok(!scm.includes(note), "完整核对无分页说明");

    const issue = "alice（srv-a）：端口映射不符";
    run(C, `OPS.platform = {...OPS.platform, partial: true, issues: [${JSON.stringify(issue)}]}`);
    scm = page(C, "#/hosts/scm");
    has(scm, "1 条核对提示");
    has(scm, note);
    ok(!scm.includes("都对得上"), "有异常时不显示通过结论");
    const home = page(C, "#/");
    has(home, issue);
    ok(!home.includes("统计可能不全"), "具体异常与分页说明分开显示");

    // #1100：核对完成回执按所有可操作未登记运行中作业计数并提示登记/纳管入口
    const L = accCtx(OV, {...ADMIN_ME, entry: "lan"}, "#/hosts/scm");
    run(L, 'OPS = {...fops(), t: D.generated + 1, op: {kind: "sync", active: false, error: null, t0: D.generated - 5, steps: [{name: "核对", state: "ok", note: "完成"}]}}');
    has(page(L, "#/hosts/scm"), "发现 2 个未登记运行中作业，可在下方「平台未登记运行中作业」一键登记为组内服务器或纳管为自用主机。");
  });
};
