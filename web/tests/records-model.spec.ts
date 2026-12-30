import { describe, expect, it, vi } from "vitest";
import type { RecordRow } from "../../labmon/types/api.generated";
import { createRecordsApiClient } from "../src/api/client";
import {
  LOG_CATS_TTL_MS,
  effView,
  isReportView,
  mergeRows,
  normalizeFilterPatch,
  tabFilter,
  toRenderGroups,
} from "../src/pages/records/model";
import { createRecordsStore } from "../src/pages/records/store";
import { loadCoreRecHelpers } from "./helpers/recGroup";

const {
  logPending: isPendingFilter,
  logHref: buildLogHref,
  rowKey,
  recGroup: groupRecords,
  splitNotifyDetail,
} = loadCoreRecHelpers();

const NOW = 1_760_000_000;

function jsonResp(body: unknown, status = 200, etag?: string): Response {
  const headers = new Headers();
  if (etag) headers.set("etag", etag);
  headers.set("content-type", "application/json");
  return new Response(status === 304 ? null : JSON.stringify(body), { status, headers });
}

describe("records model", () => {
  it("五主视图规范化、旧书签语义、筛选参数保留与清除", () => {
    expect(effView({})).toBe("key");
    expect(effView({ cat: "report" })).toBe("report");
    expect(effView({ cat: "queue" })).toBe("all");
    expect(isReportView({ view: "report" })).toBe(true);
    expect(isReportView({ cat: "report" })).toBe(true);
    expect(isReportView({ view: "report", cat: "op" })).toBe(false);
    expect(isPendingFilter({ pending: "1" })).toBe(true);
    expect(isPendingFilter({ pending: "true" })).toBe(true);
    expect(isPendingFilter({ pending: "0" })).toBe(false);

    // 默认 key 选细分分类显式保留 view=key；清除后回到简洁 #/log
    const q1 = normalizeFilterPatch({}, { cat: "queue" });
    expect(q1).toEqual({ cat: "queue", view: "key" });
    expect(buildLogHref(normalizeFilterPatch(q1, { cat: "" }))).toBe("#/log");

    // 旧 cat 链接加筛选不强塞 view=key，保留 all 语义
    const q2 = normalizeFilterPatch({ cat: "queue" }, { host: "srv-a" });
    expect(q2).toEqual({ cat: "queue", host: "srv-a" });

    // 切换主视图 Tab 保留共享参数、清除互斥参数
    const fFrom = {
      who: "OWNER",
      host: "srv-a",
      days: "7",
      q: "oom",
      cat: "notify",
      to: "amy",
      ncat: "host_lease",
      nres: "failed",
      pending: "1",
    };
    expect(tabFilter(fFrom, "report")).toEqual({
      who: "OWNER",
      host: "srv-a",
      days: "7",
      q: "oom",
      view: "report",
    });
    expect(tabFilter(fFrom, "key")).toEqual({
      who: "OWNER",
      host: "srv-a",
      days: "7",
      q: "oom",
    });
  });

  it("rowKey 防同秒同标题不同正文推送丢失；groupRecords 聚合 wait 与 op、隔离 notify/report/pmaint", () => {
    const sameSec: RecordRow[] = [
      { t: NOW, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", to: "amy", title: "实验项目", msg: "通知", detail: "任务 A 失败" },
      { t: NOW, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", to: "amy", title: "实验项目", msg: "通知", detail: "任务 B 磁盘不足" },
      { t: NOW, kind: "notify", nid: "n1", category: "project_alert", channel: "ntfy", result: "sent", to: "amy", title: "实验项目", msg: "通知", detail: "同文" },
      { t: NOW, kind: "notify", nid: "n2", category: "project_alert", channel: "ntfy", result: "sent", to: "amy", title: "实验项目", msg: "通知", detail: "同文" },
    ];
    expect(new Set(sameSec.map(rowKey)).size).toBe(4);
    const merged = mergeRows([], sameSec, "", false, 0, rowKey);
    expect(merged.length).toBe(4);

    // 同日 wait 跨多机交错聚合且不打乱高价值事件
    const noon = new Date(NOW * 1000).setHours(12, 0, 0, 0) / 1000;
    const waitGrp = groupRecords(
      [
        { t: noon - 10, kind: "wait", host: "srv-a", project: "proj-a", msg: "等卡1" },
        { t: noon - 20, kind: "wait", host: "srv-b", project: "proj-a", msg: "等卡2" },
        { t: noon - 30, kind: "wait", host: "srv-a", project: "proj-a", msg: "等卡3" },
        { t: noon - 40, kind: "dep", host: "srv-a", project: "proj-a", msg: "依赖死锁" },
      ],
      () => "queue",
    );
    expect(waitGrp.length).toBe(3);
    expect(waitGrp[0]?.rows?.length ?? 0).toBe(2);
    expect(waitGrp[1]?.rows?.length ?? 0).toBe(1);
    expect(waitGrp[2]?.rows?.[0]?.kind ?? "").toBe("dep");

    // 平台操作配对合成
    const opGrp = groupRecords(
      [
        { t: noon - 5, kind: "op_done", hosts: ["srv-b"], msg: "续租（OWNER srv-b）完成" },
        { t: noon - 15, kind: "login", hosts: ["srv-b"], msg: "登录" },
        { t: noon - 20, kind: "op_start", hosts: ["srv-b"], msg: "开始续租：OWNER srv-b" },
      ],
      (k) => (k === "login" ? "link" : "op"),
    );
    expect(opGrp.length).toBe(1);
    expect(opGrp[0]?.op?.rows.length ?? 0).toBe(3);

    // 独立组（A、B、A、C ↔ B、A、C、A）聚合键 k 可重复，但渲染 rk 必须唯一且稳定
    const rA1: RecordRow = { t: noon - 10, kind: "host_down", host: "srv-a", msg: "drop-1" };
    const rB1: RecordRow = { t: noon - 20, kind: "dep", host: "srv-b", msg: "dep-b" };
    const rA2: RecordRow = { t: noon - 30, kind: "host_down", host: "srv-a", msg: "drop-2" };
    const rC1: RecordRow = { t: noon - 40, kind: "dep", host: "srv-c", msg: "dep-c" };
    const rg1 = toRenderGroups(groupRecords([rA1, rB1, rA2, rC1], () => "link"), rowKey);
    const rg2 = toRenderGroups(groupRecords([rB1, rA1, rC1, rA2], () => "link"), rowKey);
    expect(rg1.map((x) => x.item.key)).toEqual(["host_down|srv-a", "dep|srv-b", "host_down|srv-a", "dep|srv-c"]);
    expect(new Set(rg1.map((x) => x.rk)).size).toBe(4);
    expect(new Set(rg2.map((x) => x.rk)).size).toBe(4);
    expect([...rg1.map((x) => x.rk)].sort()).toEqual([...rg2.map((x) => x.rk)].sort());

    // 即使两组锚点 rowKey 完全相同，toRenderGroups 仍通过后缀保证唯一
    const dup = toRenderGroups([
      { k: "host_down|srv-a", rows: [rA1] },
      { k: "host_down|srv-a", rows: [rA1] },
    ], rowKey);
    expect(new Set(dup.map((x) => x.rk)).size).toBe(2);

    // report_triage 与原报告相邻不误合并；不同 operation_id 的代操作不合并；notify 不合并
    const mixed = groupRecords(
      [
        { t: noon + 10, kind: "report_triage", report_id: "R-a", msg: "audit" },
        { t: noon, kind: "report", report_id: "R-a", reporter: "amy", msg: "bug" },
        { t: noon - 10, kind: "project_maintenance", operation_id: "op-1", msg: "m1" },
        { t: noon - 20, kind: "project_maintenance", operation_id: "op-2", msg: "m2" },
        sameSec[0] as RecordRow,
        sameSec[1] as RecordRow,
      ],
      () => "report",
    );
    expect(mixed.length).toBe(6);

    // 长通知详情默认截断
    const sd = splitNotifyDetail("L1\nL2\nL3");
    expect(sd.collapsible).toBe(true);
    expect(sd.preview).toBe("L1\nL2…");
    expect(splitNotifyDetail("短文").collapsible).toBe(false);
  });
});

describe("records store", () => {
  it("并发解耦、60s 限频、304 跳过、A→B→A 清 ETag、错误态与 401 回调", async () => {
    let clock = 1_000_000;
    const calls: Array<{ url: string; etag: string | null }> = [];
    const onUnauthorized = vi.fn();
    let mode: "ok" | "304" | "503" | "401" = "ok";

    const fetchFn: typeof fetch = async (input, init) => {
      const url = String(input);
      const etag = new Headers(init?.headers).get("If-None-Match");
      calls.push({ url, etag });
      if (mode === "401") return jsonResp({ error: "unauthorized" }, 401);
      if (mode === "503") return jsonResp({ error: "service unavailable" }, 503);
      if (mode === "304" && etag === '"v1"') return jsonResp(null, 304, '"v1"');
      if (url.includes("cats_only=1")) {
        return jsonResp({ view: "key", cats: { link: 1 }, views: { key: 1, all: 5 } }, 200, '"c1"');
      }
      return jsonResp(
        { view: "key", rows: [{ t: NOW - 10, kind: "host_down", host: "srv-a", msg: "掉线" }], more: false, cats: null, views: null },
        200,
        '"v1"',
      );
    };

    const client = createRecordsApiClient({ fetch: fetchFn, onUnauthorized });
    const store = createRecordsStore({ client, formatErr: (m) => `ERR:${m}`, now: () => clock });

    // 首开并发且列表不带 cats=1
    await store.load({}, "");
    expect(calls.length).toBe(2);
    expect(calls[0]?.url).not.toContain("cats=1");
    expect(calls[1]?.url).toContain("cats_only=1");

    // 60s 内增量刷新不重复请求角标，且携带 ETag 返回 304 跳过重绘
    calls.length = 0;
    mode = "304";
    clock += 15_000;
    await store.load({}, "new");
    expect(calls.length).toBe(1);
    expect(calls[0]?.etag).toBe('"v1"');
    expect(store.state.err).toBeNull();

    // 超过 60s 补刷 cats_only=1
    calls.length = 0;
    mode = "ok";
    clock += LOG_CATS_TTL_MS + 1000;
    await store.load({}, "new");
    expect(calls.some((c) => c.url.includes("cats_only=1"))).toBe(true);

    // A → B → A 清旧 ETag 不因 304 误留 B 的旧列表
    await store.load({ cat: "op" }, "");
    calls.length = 0;
    await store.load({}, "");
    expect(calls[0]?.etag).toBeNull();
    expect(calls[1]?.etag).toBeNull();

    // 503 与 401 错误态
    mode = "503";
    await store.load({}, "new");
    expect(store.state.err).toBe("ERR:service unavailable");
    mode = "401";
    await store.load({}, "new");
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    store.dispose();
  });

  it("pending=1 增量刷新全量替换并保留 old 分页；滑动时间窗剔除过期旧行", async () => {
    const winStart = NOW - 86400;
    const r1: RecordRow = { t: NOW - 10, kind: "report", report_id: "R-1", reporter: "amy", msg: "R-1" };
    const r2: RecordRow = { t: NOW - 20, kind: "report", report_id: "R-2", reporter: "bob", msg: "R-2" };
    const r3: RecordRow = { t: NOW - 30, kind: "report", report_id: "R-3", reporter: "amy", msg: "R-3" };

    let nextBody: unknown = { view: "report", rows: [r1, r2], more: true, cats: null, views: { report: 2, all: 2 } };
    const client = createRecordsApiClient({
      fetch: async () => jsonResp(nextBody, 200),
    });
    const store = createRecordsStore({ client, formatErr: (m) => m, rowKey, logPending: isPendingFilter, now: () => NOW * 1000 });
    await store.load({ view: "report", pending: "1" }, "");
    expect(store.state.rows?.map((r) => r.report_id)).toEqual(["R-1", "R-2"]);

    // 外部处置 R-1 后刷新：立即移除 R-1 并更新 more
    nextBody = { view: "report", rows: [r2], more: false, cats: null, views: { report: 2, all: 2 } };
    await store.load({ view: "report", pending: "1" }, "new");
    expect(store.state.rows?.map((r) => r.report_id)).toEqual(["R-2"]);
    expect(store.state.more).toBe(false);

    // 加载更早仍追加
    nextBody = { view: "report", rows: [r3], more: false, cats: null, views: null };
    await store.load({ view: "report", pending: "1" }, "old");
    expect(store.state.rows?.map((r) => r.report_id)).toEqual(["R-2", "R-3"]);

    // 时间窗滑动裁剪
    store.state.rows = [
      { t: winStart + 600, kind: "host_down", host: "srv-a", msg: "窗口内分页行" },
      { t: winStart - 120, kind: "host_down", host: "srv-a", msg: "已滑出窗口旧行" },
    ];
    nextBody = {
      view: "key",
      rows: [{ t: NOW - 5, kind: "op_done", host: "srv-a", msg: "新行" }],
      since: winStart,
      more: false,
      cats: null,
      views: { key: 2, all: 2 },
    };
    await store.load({ days: "1" }, "new");
    expect(store.state.rows.map((r) => r.msg)).toEqual(["新行", "窗口内分页行"]);
    store.dispose();
  });
});
