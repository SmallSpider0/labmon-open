"use strict";

module.exports = function registerFleetSync({t, ok, has, accCtx, run, page, OV, ADMIN_ME}) {
  t("overview", "历史作业截断仅在平台服务器页显示灰字", () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    run(C, 'OPS = {...fops(), t: D.generated + 1, platform: {t: D.generated, issues: [], partial_history: true}}');
    const note = "历史已停作业未展开";
    has(run(C, "syncLine()"), note);
    has(page(C, "#/hosts/scm"), note);
    ok(!page(C, "#/").includes(note), "总览只汇总实际核对问题");
    run(C, 'OPS.platform = {...OPS.platform, partial_history: false, issues: ["运行中作业统计可能不全"]}');
    has(run(C, "syncLine()"), "1 条核对提示");
    has(page(C, "#/"), "运行中作业统计可能不全");
  });
};
