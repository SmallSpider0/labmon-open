// Python 仍按原分组逐项断言。这里校验每个子进程只返回自己领到的完整集合。
"use strict";
const {execFile} = require("node:child_process");
const {promisify} = require("node:util");
const path = require("node:path");
const assert = require("node:assert/strict");
const ledger = require("./ledger.json");
const pair = row => JSON.stringify([row.g, row.n]);

function partition(rows, width) {
  const counts = new Map();
  for (const {g} of rows) counts.set(g, (counts.get(g) || 0) + 1);
  const lanes = Array.from({length: width}, () => ({groups: [], load: 0}));
  for (const [g, count] of [...counts].sort((a, b) => b[1] - a[1])) {
    const lane = lanes.reduce((a, b) => a.load <= b.load ? a : b);
    lane.groups.push(g);
    lane.load += count;
  }
  return lanes.filter(l => l.load).map(l => l.groups);
}

async function collect(rows, lanes, run) {
  const expected = new Set(rows.map(pair));
  assert.ok(expected.size && expected.size === rows.length, "页面账本为空或重复");
  assert.deepEqual(lanes.flat().sort(), [...new Set(rows.map(r => r.g))].sort(), "分组遗漏或重复");
  const batches = await Promise.all(lanes.map(async groups => {
    const batch = await run(groups);
    for (const row of batch) {
      assert.ok(groups.includes(row.g) && typeof row.ok === "boolean", "跨组结果或缺少断言状态");
      assert.ok(expected.delete(pair(row)), "重复或未登记的页面断言 " + pair(row));
    }
    return batch;
  }));
  assert.equal(expected.size, 0, "缺少页面断言 " + [...expected].slice(0, 3).join(", "));
  return batches.flat();
}

async function main(dir) {
  const rows = ledger.tests.filter(row => (row.runner ?? "legacy") === "legacy");
  const value = process.env.LABMON_PAGES_WORKERS ?? "1";
  if (!/^[1-9][0-9]*$/.test(value)) throw new Error("LABMON_PAGES_WORKERS 必须为正整数");
  const width = Math.min(Number(value), new Set(rows.map(row => row.g)).size);
  const controller = new AbortController();
  try {
    const results = await collect(rows, partition(rows, width), async groups => {
      // 单路直接在当前进程跑完整检查，仍由 collect 核对账本。
      if (width === 1) return require("./check.js");
      const {stdout} = await promisify(execFile)(process.execPath, [path.join(__dirname, "check.js"), dir, ...groups],
        {signal: controller.signal, killSignal: "SIGKILL", env: {...process.env, LABMON_PAGE_SHARD: "1"}});
      return JSON.parse(stdout);
    });
    process.stdout.write(JSON.stringify(results));
  } finally {
    controller.abort();
  }
}

module.exports = {partition, collect};
if (require.main === module) main(process.argv[2]).catch(err => {
  console.error(err.message);
  process.exitCode = 1;
});
