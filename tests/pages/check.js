// 页面脚本的行为检查统一入口：一个 node 进程里把渲染好的两页脚本装进 DOM 桩，按页面/主题加载 tests/pages/checks/*.js，所有断言的结果以 JSON 打到标准输出。
// 由 tests/test_pages.py 调：node check.js <工作目录> [分组名...]，目录里是渲染出的 overview.html / page.html / login.html、抽出的 *.js 与各份快照 JSON。
// 结果一行一条：{g: 分组, n: 名字, ok: 过没过, d: 没过时的说明}
"use strict";
const {createHarness} = require("./checks/helpers.js");

const W = process.argv[2];
if (!W) {
  process.stderr.write("用法：node tests/pages/check.js <工作目录> [分组名...]\n");
  process.exit(2);
}

const groups = process.argv.slice(3).filter(Boolean);
const groupFilter = groups.length ? new Set(groups) : null;
// 并行时未登记的新分组也必须报错，不能被所有过滤器同时丢弃。
if (process.env.LABMON_PAGE_SHARD === "1") {
  const known = new Set(require("./ledger.json").tests.filter(r => (r.runner ?? "legacy") === "legacy").map(r => r.g));
  groupFilter.has = g => {
    if (!known.has(g)) throw new Error("未登记页面分组 " + g);
    return Set.prototype.has.call(groupFilter, g);
  };
}
const ctx = createHarness(W, groupFilter);

const fs = require("fs");
const path = require("path");

const MODULES = [
  "./checks/home.js",
  "./checks/host.js",
  "./checks/fleet.js",
  "./checks/fleet_sync.js",
  "./checks/members.js",
  "./checks/manage.js",
  "./checks/project.js",
  "./checks/timeline.js",
  "./checks/ui_perf.js",
  "./checks/common.js",
  "./checks/account.js",
  "./checks/ephemeral.js",
  "./checks/mobile.js",
  "./checks/help.js",
  "./checks/morph.js",
  "./checks/announcements.js",
  "./checks/storage.js",
  "./checks/auth_scope.js",
  "./checks/joint.js",
  "./checks/share_group.js",
  "./checks/pool_limit.js",
  "./checks/per_host.js",
  "./checks/maintenance.js",
];

// 防漏接自检：checks/*.js（排除公共 helpers.js）必须与 MODULES 一一对应，且无重复或死路径
const checksDir = path.join(__dirname, "checks");
const diskMods = fs.readdirSync(checksDir).filter(f => f.endsWith(".js") && f !== "helpers.js").sort();
const regMods = MODULES.map(m => m.replace(/^\.\/checks\//, ""));
const regSet = new Set(regMods);
if (regSet.size !== regMods.length) {
  process.stderr.write("check.js MODULES 存在重复项\n");
  process.exit(2);
}
const missing = diskMods.filter(f => !regSet.has(f));
const extra = regMods.filter(f => !diskMods.includes(f));
if (missing.length || extra.length) {
  process.stderr.write(`check.js MODULES 与 checks/ 不一致：漏登=${JSON.stringify(missing)} 多余=${JSON.stringify(extra)}\n`);
  process.exit(2);
}

for (const mod of MODULES) {
  require(mod)(ctx);
}

const results = ctx.finish();
if (require.main === module) results.then(rows => process.stdout.write(JSON.stringify(rows)));
else module.exports = results;
