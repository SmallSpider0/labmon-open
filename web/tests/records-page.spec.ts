import { readFileSync } from "node:fs";
import path from "node:path";
import { flushPromises, mount } from "@vue/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import type { Language, RecordRow, RecordsResp, ReportTriageResp } from "../../labmon/types/api.generated";
import { createRecordsApiClient } from "../src/api/client";
import type { OverviewHostBridge, RecordsFilter, RecordsHostContext } from "../src/bridge/types";
import RecordsPage from "../src/pages/records/RecordsPage.vue";
import { loadCoreRecHelpers } from "./helpers/recGroup";

const REPO_ROOT = path.resolve(__dirname, "../..");
const NOW = Math.floor(new Date(2026, 5, 10, 12, 0, 0).getTime() / 1000);
const HAN = /[\u4e00-\u9fff]/;

const ZH_COMMON = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/common.json"), "utf8")) as Record<string, string>;
const EN_COMMON = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/common.json"), "utf8")) as Record<string, string>;
const ZH_MEMBER = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/member.json"), "utf8")) as Record<string, string>;
const EN_MEMBER = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/member.json"), "utf8")) as Record<string, string>;
const ZH_ADMIN = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/admin.json"), "utf8")) as Record<string, string>;
const EN_ADMIN = JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/admin.json"), "utf8")) as Record<string, string>;

const DICTS: Record<Language, Record<string, Record<string, string>>> = {
  "zh-CN": { common: ZH_COMMON, member: ZH_MEMBER, admin: ZH_ADMIN },
  en: { common: EN_COMMON, member: EN_MEMBER, admin: EN_ADMIN },
};

function makeT(lang: Language) {
  return (key: string, params?: Readonly<Record<string, unknown>>) => {
    const dot = key.indexOf(".");
    const dom = dot > 0 ? key.slice(0, dot) : "common";
    const sub = dot > 0 ? key.slice(dot + 1) : key;
    let text = DICTS[lang][dom]?.[sub] ?? key;
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        text = text.replaceAll(`{${k}}`, String(v));
      }
    }
    return text;
  };
}

function makeContext(overrides: Partial<RecordsHostContext> = {}): RecordsHostContext {
  return {
    live: true,
    isAdmin: true,
    canFullScope: true,
    generated: NOW,
    currentHash: "#/log",
    reportsSummary: { pending: 2, total: 5 },
    hosts: [
      { id: "srv-a", label: "Node A" },
      { id: "srv-b", label: "Node B" },
    ],
    hostIds: ["srv-a", "srv-b"],
    serverIds: [],
    hostLabels: { "srv-a": "Node A", "srv-b": "Node B" },
    hostHolders: {},
    eventCats: [
      ["link", "连接与掉线"],
      ["op", "平台操作"],
      ["queue", "队列"],
      ["notify", "推送"],
      ["report", "问题报告"],
    ],
    projects: [
      { id: "proj-a", title: "Project Alpha" },
      { id: "proj-amy", title: "Amy Project" },
    ],
    visibleProjectIds: ["proj-a"],
    projectColors: { "proj-a": "#378ADD", "proj-amy": "#5DCAA5" },
    accounts: [
      { name: "boss", person: "boss" },
      { name: "alice", person: "甲" },
      { name: "bob", person: "乙" },
    ],
    people: ["OWNER", "PERSON3"],
    opNames: { renew: "续租" },
    ...overrides,
  };
}

function makeBridge(
  lang: Language,
  fetchFn: typeof fetch,
  navSpy = vi.fn(),
  patchSummary = vi.fn(),
  onUnauthorized = vi.fn(),
  selectingSpy = vi.fn(() => false),
  fitPopsSpy = vi.fn(),
  hostCtx?: () => RecordsHostContext,
): OverviewHostBridge {
  const t = makeT(lang);
  const eventKind = (kind: string) => {
    if (kind === "host_down") return { label: t("common.evk_host_down"), tone: "bad", cat: "link" };
    if (kind === "op_start" || kind === "op_done") return { label: t("common.evk_op_done"), tone: "ok", cat: "op" };
    if (kind === "project_maintenance") return { label: t("common.evk_project_maintenance"), tone: "warn", cat: "op" };
    if (kind === "report") return { label: t("common.evk_report"), tone: "warn", cat: "report" };
    if (kind === "report_triage") return { label: t("common.evk_report_triage"), tone: "ok", cat: "report" };
    return { label: kind, tone: "mute", cat: "queue" };
  };
  const recHelpers = loadCoreRecHelpers(hostCtx, (k) => eventKind(k).cat);
  const statuses: ReadonlyArray<readonly [string, string, string]> = [
    ["accepted", t("common.rt_accepted"), "warn"],
    ["fixed", t("common.rt_fixed"), "ok"],
    ["deployed", t("common.rt_deployed"), "ok"],
    ["closed", t("common.rt_closed"), "ok"],
    ["duplicate", t("common.rt_duplicate"), "mute"],
    ["out_of_scope", t("common.rt_out_of_scope"), "mute"],
    ["wontfix", t("common.rt_wontfix"), "mute"],
    ["need_info", t("common.rt_need_info"), "warn"],
  ];
  const statusMap = new Map(statuses.map(([k, l, tone]) => [k, { label: l, tone }]));
  return {
    t,
    lang: () => lang,
    nav: navSpy,
    selecting: selectingSpy,
    fitPops: fitPopsSpy,
    syncTopHeight: vi.fn(),
    groupRecords: recHelpers.recGroup,
    rowKey: recHelpers.rowKey,
    hostsOf: recHelpers.hostsOf,
    logPending: recHelpers.logPending,
    logHref: recHelpers.logHref,
    recName: recHelpers.recName,
    recText: recHelpers.recText,
    recDest: recHelpers.recDest,
    splitNotifyDetail: recHelpers.splitNotifyDetail,
    apiClient: createRecordsApiClient({ fetch: fetchFn, onUnauthorized }),
    iconSvg: () => "<svg></svg>",
    helpTipHtml: (k) => `<button data-htip="${k}">?</button>`,
    ts: (sec) => `06-10 ${new Date(sec * 1000).toTimeString().slice(0, 5)}`,
    tsHM: (sec) => new Date(sec * 1000).toTimeString().slice(0, 5),
    tsMD: (sec) => `${String(new Date(sec * 1000).getMonth() + 1).padStart(2, "0")}-${String(new Date(sec * 1000).getDate()).padStart(2, "0")}`,
    eventKind,
    eventCatLabel: (cat, fb) => t(`common.ecat_${cat}`) !== `common.ecat_${cat}` ? t(`common.ecat_${cat}`) : (fb || cat),
    fleetOpLabel: (name) => (name === "续租" || name === "renew" ? t("common.fop_renew") : name),
    pushCats: () => [
      { id: "host_lease", label: t("common.pcat_host_lease") },
      { id: "project_alert", label: t("common.pcat_project_alert") },
      { id: "session_action", label: t("common.pcat_session_action") },
      { id: "fleet_ops", label: t("common.pcat_fleet_ops") },
      { id: "test", label: t("common.pcat_test") },
    ],
    pushCatLabel: (id) => t(`common.pcat_${id}`),
    notifyChanLabel: (ch) => (ch === "bark" ? "Bark" : ch === "ntfy" ? "ntfy" : ch),
    notifyResEntries: () => [
      ["sent", t("common.nres_sent")],
      ["suppressed", t("common.nres_suppressed")],
      ["failed", t("common.nres_failed")],
    ],
    notifyResLabel: (id) => t(`common.nres_${id}`),
    notifyCategoryOf: (row) => String(row.category || (row.kind === "session_notify" ? "session_action" : "")),
    notifyResultMeta: (row) => {
      const r = String(row.result || "sent");
      const code = String(row.reason_code || row.code || "");
      if (r === "sent") return [t("common.nres_sent"), "ok"];
      if (r === "suppressed") {
        if (code === "muted" || code === "cat_disabled") return [t("common.nres_muted"), "mute"];
        if (code === "dnd" || code === "info_muted") return [t("common.nres_blocked"), "mute"];
        return [t(code === "cooldown" ? "common.nres_limited" : "common.nres_blocked"), "warn"];
      }
      return [t("common.nres_failed"), "bad"];
    },
    notifySummaryText: (row) => `${t(`common.pcat_${String(row.category || "project_alert")}`)} ${String(row.to || "")}`,
    notifyReasonText: (row) => {
      const code = String(row.reason_code || row.code || "");
      if (lang === "en") {
        if (code === "cat_disabled" || code === "muted") return t("common.nwhy_cat_disabled", { cat: t(`common.pcat_${String(row.reason_cat || row.category || "project_alert")}`) });
        if (code === "dnd") return t("common.nwhy_dnd");
        if (code === "info_muted") return t("common.nwhy_info_muted");
        if (code === "no_push") return t("common.nwhy_no_push");
        if (code === "cooldown") return t("common.nwhy_cooldown");
      }
      return String(row.reason || row.error || code || "");
    },
    reportKindMeta: (k) => (k === "bug" ? { label: t("common.rep_bug"), tone: "bad" } : k === "idea" ? { label: t("common.rep_idea"), tone: "mute" } : null),
    reportTriageMeta: (st) => statusMap.get(st) ?? null,
    reportTriageLabel: (st) => statusMap.get(st)?.label ?? st,
    reportTriagePendingLabel: () => t("common.rt_pending"),
    reportTriageEntries: () => statuses,
    maintenanceMeta: (row) => ({
      title: t(row.action === "kill" ? "common.feat_maintenance_kill_label" : "common.feat_maintenance_retry_label"),
      label: t(row.action === "kill" ? (row.requeue ? "common.maint_res_kill_requeue" : "common.maint_res_kill") : "common.maint_res_succeeded"),
      tone: "ok",
    }),
    maintenanceText: (row) => `${String(row.actor || "")} ${String(row.actual_host || "")} ${String(row.job || "")}`,
    maintenanceDetail: (row) => `${String(row.operation_id || "")} ${String(row.reason || "")}`,
    patchReportsSummary: patchSummary,
    onUnauthorized,
  };
}

function mkJson(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function mountPage(opts: {
  lang?: Language;
  filter?: RecordsFilter;
  context?: RecordsHostContext;
  rows?: RecordRow[];
  cats?: Record<string, number> | null;
  views?: Record<string, number> | null;
  more?: boolean;
  fetchFn?: typeof fetch;
  navSpy?: ReturnType<typeof vi.fn>;
  patchSummary?: ReturnType<typeof vi.fn>;
  onUnauthorized?: ReturnType<typeof vi.fn>;
  selectingSpy?: ReturnType<typeof vi.fn>;
  fitPopsSpy?: ReturnType<typeof vi.fn>;
}) {
  const lang = opts.lang ?? "zh-CN";
  const rows = opts.rows ?? [];
  const views = opts.views === undefined ? { key: rows.length, alerts: 0, ops: 0, report: 0, all: rows.length } : opts.views;
  const cats = opts.cats === undefined ? { link: 1, op: 1 } : opts.cats;
  const fetchFn: typeof fetch = opts.fetchFn ?? (async (url) => {
    const u = String(url);
    if (u.includes("cats_only=1")) {
      return mkJson({ view: "key", cats: cats ?? {}, views: views ?? {} });
    }
    const resp: RecordsResp = { view: "key", rows, more: !!opts.more, cats: null, views: null };
    return mkJson(resp);
  });
  const navSpy = opts.navSpy ?? vi.fn();
  const selectingSpy = opts.selectingSpy ?? vi.fn(() => false);
  const fitPopsSpy = opts.fitPopsSpy ?? vi.fn();
  const hostCtx = opts.context ?? makeContext();
  const bridge = makeBridge(lang, fetchFn, navSpy, opts.patchSummary, opts.onUnauthorized, selectingSpy, fitPopsSpy, () => hostCtx);
  const w = mount(RecordsPage, {
    attachTo: document.body,
    props: {
      lang,
      filter: opts.filter ?? {},
      context: hostCtx,
      bridge,
    },
  });
  return { w, navSpy, selectingSpy, fitPopsSpy, bridge };
}

function assertClean(html: string): void {
  expect(html).not.toMatch(/\b(NaN|undefined|Infinity)\b/);
}

describe("RecordsPage migrated ledger cases", () => {
  beforeEach(() => {
    document.body.innerHTML = '<nav id="v2-log-tabs" class="ftabs lgtabs" data-own></nav>';
  });

  it("[ledger:overview:18b5d6e414] #939 五主视图顶栏 Teleport、时间窗分段、单层筛选与隐藏等待提示", async () => {
    const rows: RecordRow[] = [
      { t: NOW - 10, kind: "host_down", host: "srv-a", msg: "srv-a 掉线" },
      { t: NOW - 20, kind: "dep", host: "srv-a", project: "proj-a", msg: "依赖死锁" },
    ];
    const { w } = mountPage({ rows, views: { key: 2, alerts: 2, ops: 0, report: 1, all: 52 } });
    await flushPromises();
    const tabsEl = document.getElementById("v2-log-tabs")!;
    expect(tabsEl.querySelectorAll("a.ftab").length).toBe(5);
    expect(tabsEl.textContent).toContain("关键动态");
    expect(tabsEl.textContent).toContain("异常与提醒");
    expect(tabsEl.textContent).toContain("运维与变更");
    expect(tabsEl.textContent).toContain("问题报告");
    expect(tabsEl.textContent).toContain("全部原始");
    const html = w.html();
    assertClean(html);
    expect(html).toContain("class=\"seg lgdays\"");
    expect(html).toContain("data-fmenu=\"lg:cat\"");
    expect(html).toContain("data-fmenu=\"lg:host\"");
    expect(html).not.toContain("<select");
    expect(html).toContain("已隐藏 50 条高频队列等待");
    await w.find('[data-fmenu="lg:cat"]').trigger("click");
    expect(w.find('[data-fmpop="lg:cat"]').exists()).toBe(true);
    expect(w.find('[data-fmopt="lg:cat"][data-fmval="link"]').exists()).toBe(true);
    w.unmount();
  });

  it("[ledger:overview:e7b27ff7e5] #939 切换细分分类保留有效主视图并支持全部原始切回关键动态", async () => {
    const navSpy = vi.fn();
    const { w } = mountPage({ filter: {}, cats: { link: 1, op: 1, queue: 11 }, views: { key: 1, alerts: 0, ops: 0, report: 0, all: 12 }, navSpy });
    await flushPromises();
    await w.find('[data-lg="view"][data-v="all"]').trigger("click");
    expect(navSpy).toHaveBeenCalledWith("#/log?view=all");
    await w.setProps({ filter: { view: "all" } });
    await flushPromises();
    expect(w.find('[data-lg="view"][data-v="key"]').exists()).toBe(true);
    await w.find('[data-fmenu="lg:cat"]').trigger("click");
    await w.find('[data-fmopt="lg:cat"][data-fmval="queue"]').trigger("click");
    expect(navSpy).toHaveBeenLastCalledWith("#/log?view=all&cat=queue");
    w.unmount();
  });

  it("[ledger:overview:fad6afb7d1] #1577 列表与 cats_only=1 解耦并发，角标慢或失败不阻塞列表", async () => {
    let rejectCats: ((err: Error) => void) | null = null;
    const rejHolder: { fn: ((err: Error) => void) | null } = { fn: null };
    const calls: string[] = [];
    const fetchFn: typeof fetch = async (url) => {
      const u = String(url);
      calls.push(u);
      if (u.includes("cats_only=1")) {
        return new Promise<Response>((_, rej) => { rejHolder.fn = rej; });
      }
      return mkJson({ view: "key", rows: [{ t: NOW - 10, kind: "host_down", host: "srv-a", msg: "列表先到" }], more: false, cats: null, views: null });
    };
    const { w } = mountPage({ fetchFn });
    await flushPromises();
    expect(calls.length).toBe(2);
    expect(calls[0]).not.toContain("cats=1");
    expect(calls[1]).toContain("cats_only=1");
    expect(w.text()).toContain("列表先到");
    expect(w.find(".rn-err").exists()).toBe(false);
    void rejectCats;
    rejHolder.fn?.(new Error("boom"));
    await flushPromises();
    expect(w.text()).toContain("列表先到");
    expect(w.find(".rn-err").exists()).toBe(false);
    w.unmount();
  });

  it("[ledger:overview:2c154bf585] #604 按天分块渲染，新来记录与加载更早稳定保留已有日期 key", async () => {
    const rows: RecordRow[] = Array.from({ length: 120 }, (_, i) => ({
      t: NOW - 120 - i * 1800,
      kind: "queue",
      host: "srv-a",
      msg: `第 ${i} 条`,
    }));
    const { w } = mountPage({ rows, more: true });
    await flushPromises();
    const blks0 = w.findAll("section.lgblk");
    expect(blks0.length).toBeGreaterThanOrEqual(2);
    const mid = blks0[1]!.element;
    expect(w.find('[data-lg="more"]').exists()).toBe(true);
    expect(blks0[0]!.attributes("data-mk")).toMatch(/^d:/);
    // 展开首行明细不影响其他日期块 DOM 节点
    await w.find(".rr-n").trigger("click");
    await nextTick();
    expect(w.findAll("section.lgblk")[1]!.element).toBe(mid);
    w.unmount();
  });

  it("[ledger:overview:1055520c26] #604 overview.css 保持 content-visibility: auto 与 .lgblk:has(.pop) 解除包含", async () => {
    const css = readFileSync(path.join(REPO_ROOT, "labmon/overview.css"), "utf8");
    expect(/\.lgblk\s*\{[^}]*content-visibility:\s*auto/.test(css)).toBe(true);
    expect(/\.lgblk:has\(\.pop\)\s*\{\s*content-visibility:\s*visible;?\s*\}/.test(css)).toBe(true);
    expect(/\.rr-b\s*\{[^}]*min-width:\s*0/.test(css)).toBe(true);
    expect(/\.rr-m\s+\.nw[^{]*\{[^}]*white-space:\s*normal/.test(css)).toBe(true);
    expect(/\.rr-d\s*\{[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word/.test(css)).toBe(true);
    expect(/\.card\.rlog\s*\{\s*padding-top:\s*0;?\s*\}/.test(css)).toBe(true);
    const { w } = mountPage({ rows: [{ t: NOW - 5, kind: "report", report_id: "R-x", reporter: "amy", host: "srv-a", msg: "R-x · 现象" }] });
    await flushPromises();
    await w.find('[data-rtriage="open"][data-rid="R-x"]').trigger("click");
    expect(w.find("section.lgblk .pop").exists()).toBe(true);
    w.unmount();
  });

  it("[ledger:overview:769478ce4c] 问题报告逐条查看、证据转义、8 态处置浮窗与管理员权限隔离", async () => {
    const evidence = "<img src=x>\n第二行";
    const rows: RecordRow[] = [
      { kind: "report", report_id: "R-a", reporter: "amy", report_kind: "bug", host: "srv-a", project: "proj-a", t: NOW, occurred: NOW - 3600, msg: "R-a · <script>", detail: evidence, triage: { status: "accepted", issue: 379, note: "<b>ok</b>", by: "boss", t: NOW - 30 } },
      { kind: "report", report_id: "R-b", reporter: "amy", host: "srv-a", project: "proj-a", t: NOW - 1, msg: "R-b · pending", detail: evidence },
      { kind: "report", report_id: "R-c", reporter: "amy", report_kind: "idea", project: "proj-a", t: NOW - 2, msg: "R-c · idea", triage: { status: "deployed", issue: 380, by: "boss", t: NOW - 5 } },
    ];
    let savedBody: unknown = null;
    const patchSummary = vi.fn();
    const fetchFn: typeof fetch = async (url, init) => {
      const u = String(url);
      if (u === "api/report/triage") {
        savedBody = JSON.parse(String(init?.body ?? "{}"));
        const resp: ReportTriageResp = {
          rc: 0, out: "ok", report_id: "R-a", report_ids: ["R-a"],
          triage: { status: "wontfix", issue: 400, note: "已处理", by: "boss", t: NOW },
          reports_summary: { pending: 1, total: 5 },
        };
        return mkJson(resp);
      }
      if (u.includes("cats_only=1")) return mkJson({ view: "report", cats: { report: 3 }, views: { report: 3, all: 3 } });
      return mkJson({ view: "report", rows, more: false, cats: null, views: null });
    };
    const { w } = mountPage({ filter: { cat: "report" }, rows, fetchFn, patchSummary });
    await flushPromises();
    const html = w.html();
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("&lt;img src=x&gt;");
    expect(w.find(".rr-d img").exists()).toBe(false);
    expect(w.find(".rr-tn b").exists()).toBe(false);
    expect(w.findAll(".rr-d").map((d) => d.element.innerHTML).join("\n")).not.toContain("<img src=x>");
    expect(w.find(".rr-tn").element.innerHTML).not.toContain("<b>ok</b>");
    expect(html).toContain(">故障</span>");
    expect(html).toContain(">建议</span>");
    expect(html).toContain("#379");
    expect(html).toContain("待处理");
    expect(html).toContain("已部署");

    await w.find('[data-rtriage="open"][data-rid="R-a"]').trigger("click");
    const stOpts = w.findAll("[data-rtst]").map((x) => x.attributes("data-rtst")).join(",");
    expect(stOpts).toBe("accepted,fixed,deployed,closed,duplicate,out_of_scope,wontfix,need_info");
    expect(w.html()).not.toContain("<select");
    await w.find('[data-rtst="wontfix"]').trigger("click");
    await w.find('[data-pop-field="issue"]').setValue("0");
    await w.find('[data-rtriage="save"]').trigger("click");
    expect(w.find(".rn-err").exists()).toBe(true);
    await w.find('[data-pop-field="issue"]').setValue("400");
    await w.find('[data-pop-field="note"]').setValue("已处理");
    await w.find('[data-rtriage="save"]').trigger("click");
    await flushPromises();
    expect(savedBody).toEqual({ report_id: "R-a", status: "wontfix", issue: 400, note: "已处理" });
    expect(patchSummary).toHaveBeenCalledWith({ pending: 1, total: 5 });
    w.unmount();

    // 普通用户不得出现处置按钮
    const { w: wu } = mountPage({ filter: { cat: "report" }, rows, context: makeContext({ isAdmin: false, canFullScope: false }) });
    await flushPromises();
    expect(wu.find("[data-rtriage]").exists()).toBe(false);
    expect(wu.text()).toContain("故障");
    wu.unmount();
  });

  it("[ledger:overview:c2cb2ed3fb] #1186 P2 待处理空态、无幽灵筛选 chip 与 reports_summary 变化自动刷新", async () => {
    let listCalls = 0;
    const fetchFn: typeof fetch = async (url) => {
      const u = String(url);
      if (u.includes("cats_only=1")) return mkJson({ view: "report", cats: { report: 0 }, views: { report: 0, all: 0 } });
      listCalls += 1;
      return mkJson({ view: "report", rows: [], more: false, cats: null, views: { report: 0, all: 0 } });
    };
    const { w } = mountPage({ filter: { view: "report", pending: "1" }, fetchFn });
    await flushPromises();
    expect(w.text()).toContain("暂无待处理问题报告");
    expect(w.text()).toContain("查看全部报告");
    expect(listCalls).toBe(1);

    await w.setProps({ context: makeContext({ reportsSummary: { pending: 0, total: 5 } }) });
    await flushPromises();
    expect(listCalls).toBe(2);

    // 深链残留参数全部作为 chip 可清除，不误报无报告空态
    await w.setProps({ filter: { view: "report", since: String(NOW - 3600), who: "amy", to: "bob", ncat: "host_lease", nres: "failed" } });
    await flushPromises();
    for (const k of ["since", "who", "to", "ncat", "nres"]) {
      expect(w.find(`[data-lg="rm"][data-k="${k}"]`).exists()).toBe(true);
    }
    expect(w.text()).toContain("没有符合筛选的记录");
    w.unmount();
  });

  it("[ledger:overview:ab89b57a3a] #812/#1767 推送分类色标、降噪折叠、合并条数、角色可见性与大小写去重", async () => {
    const longDet = "第 1 行告警明细\n第 2 行告警明细\n第 3 行告警明细";
    const rows: RecordRow[] = [
      { t: NOW - 10, kind: "notify", nid: "u1", category: "host_lease", severity: "urgent", count: 2, channel: "bark", result: "sent", to: "alice", title: "srv-a 掉线", msg: "通知1", detail: longDet },
      { t: NOW - 20, kind: "notify", nid: "i1", category: "fleet_ops", severity: "info", channel: "bark", result: "sent", to: "boss", title: "维护完成", msg: "通知2", detail: "例行巡检" },
      { t: NOW - 30, kind: "notify", nid: "w1", category: "project_alert", severity: "warn", channel: "ntfy", result: "suppressed", code: "dnd", reason: "免打扰", to: "alice", msg: "通知3" },
      { t: NOW - 40, kind: "notify", nid: "f1", category: "project_alert", channel: "bark", result: "failed", code: "send_failed", error: "HTTP 502", to: "bob", msg: "通知4" },
    ];
    const { w } = mountPage({ filter: { cat: "notify", to: "ALICE" }, rows });
    await flushPromises();
    const html = w.html();
    assertClean(html);
    expect(html).toContain("rr ok rr-info");
    expect(html).toContain("紧急");
    expect(html).toContain("常规");
    expect(html).toContain("合并 2 条");
    expect(html).toContain("rr-d-clip");
    expect(html).not.toContain("第 3 行告警明细");
    expect(html).toContain("rr bad");
    expect(html).toContain("HTTP 502");
    expect(html).toContain("data-rto=\"alice\"");
    // 展开第 3 行
    await w.find(".rr-d-btn").trigger("click");
    expect(w.text()).toContain("第 3 行告警明细");
    // 大小写变体去重
    await w.find('[data-fmenu="lg:to"]').trigger("click");
    expect(w.find('[data-fmpop="lg:to"]').text()).not.toContain(">ALICE<");
    w.unmount();

    // 普通用户无 lg:to 菜单与 data-rto
    const { w: wu } = mountPage({ filter: { cat: "notify" }, rows: [rows[0] as RecordRow], context: makeContext({ isAdmin: false, canFullScope: false }) });
    await flushPromises();
    expect(wu.find('[data-fmenu="lg:to"]').exists()).toBe(false);
    expect(wu.find("[data-rto]").exists()).toBe(false);
    wu.unmount();
  });

  it("[ledger:auth_scope:686a83c1dc] 管理员支持范围切换与项目筛选参数", async () => {
    const navSpy = vi.fn();
    const { w } = mountPage({ filter: { project: "proj-amy", scope: "all" }, navSpy });
    await flushPromises();
    expect(w.find('[data-lg="scope"]').exists()).toBe(true);
    expect(w.find('[data-lg="rm"][data-k="project"]').exists()).toBe(true);
    expect(w.find('[data-lg="rm"][data-k="scope"]').exists()).toBe(true);
    await w.find('[data-lg="scope"][data-v=""]').trigger("click");
    expect(navSpy).toHaveBeenCalledWith("#/log?project=proj-amy");
    w.unmount();
  });

  it("[ledger:overview:e55bb65cdb] 路由 #/log 渲染不报错、不漏 NaN/undefined 且离线零请求", async () => {
    const fetchFn = vi.fn();
    const { w: wOff } = mountPage({ context: makeContext({ live: false }), fetchFn: fetchFn as unknown as typeof fetch });
    await flushPromises();
    expect(fetchFn).not.toHaveBeenCalled();
    expect(wOff.text()).toContain("labmon serve");
    assertClean(wOff.html());
    wOff.unmount();

    const { w } = mountPage({ rows: [{ t: NOW, kind: "host_down", host: "srv-a", msg: "掉线" }] });
    await flushPromises();
    assertClean(w.html());
    assertClean(document.getElementById("v2-log-tabs")!.innerHTML);
    w.unmount();
  });

  it("[ledger:overview:2ed63f65ec] 路由 #/log?host=srv-a&cat=op&q=x 渲染不报错、不漏 NaN/undefined", async () => {
    const { w } = mountPage({ filter: { host: "srv-a", cat: "op", q: "x" }, rows: [] });
    await flushPromises();
    assertClean(w.html());
    expect(w.find('[data-lg="rm"][data-k="host"]').exists()).toBe(true);
    expect(w.find('[data-lg="rm"][data-k="cat"]').exists()).toBe(true);
    expect(w.find('[data-lg="rm"][data-k="q"]').exists()).toBe(true);
    w.unmount();
  });

  it("[ledger:sparse:d1e3ec9528] 稀疏快照路由 #/log 渲染不报错、不漏 NaN/undefined", async () => {
    const sparse = makeContext({
      hosts: [], hostIds: [], hostLabels: {}, hostHolders: {},
      eventCats: [], projects: [], visibleProjectIds: [], projectColors: {},
      accounts: [], people: [], opNames: {}, reportsSummary: null,
    });
    const { w } = mountPage({ context: sparse, rows: [{ t: NOW, kind: "unknown_kind", msg: "稀疏记录" }], cats: null, views: null });
    await flushPromises();
    assertClean(w.html());
    expect(w.text()).toContain("稀疏记录");
    w.unmount();
  });

  it("英文界面零汉字残留、代操作不合并、以及搜索防抖与 Enter/Esc", async () => {
    const rows: RecordRow[] = [
      { t: NOW - 10, kind: "notify", nid: "e1", category: "host_lease", channel: "ntfy", result: "suppressed", reason_code: "dnd", to: "alice", msg: "notify" },
      { t: NOW - 20, kind: "project_maintenance", operation_id: "op-1", action: "kill", actual_host: "nodeA", job: "t1", actor: "boss", result: "succeeded", requeue: false, msg: "m1" },
      { t: NOW - 30, kind: "project_maintenance", operation_id: "op-2", action: "kill", actual_host: "nodeA", job: "t2", actor: "boss", result: "succeeded", requeue: true, msg: "m2" },
    ];
    const navSpy = vi.fn();
    const { w } = mountPage({ lang: "en", filter: { cat: "notify" }, rows, navSpy, context: makeContext({ hosts: [{ id: "srv-a", label: "Node A" }], eventCats: [["notify", "Push"]], projects: [{ id: "proj-a", title: "Alpha" }], accounts: [{ name: "alice" }], people: ["ALICE"] }) });
    await flushPromises();
    const text = (document.getElementById("v2-log-tabs")!.textContent ?? "") + " " + w.text();
    expect(HAN.test(text)).toBe(false);
    expect(text).toContain("op-1");
    expect(text).toContain("op-2");
    expect(text).not.toContain("×2");

    const inp = w.find("#lgq");
    await inp.setValue("oom");
    await inp.trigger("keydown", { key: "Enter", isComposing: true });
    expect(navSpy).not.toHaveBeenCalled();
    await inp.trigger("keydown", { key: "Enter" });
    expect(navSpy).toHaveBeenCalledWith("#/log?cat=notify&q=oom");
    await inp.trigger("keydown", { key: "Escape" });
    expect(navSpy).toHaveBeenLastCalledWith("#/log?cat=notify");
    w.unmount();
  });

  it("#549 普通用户无人员列表时隐藏空成员菜单，带 who 参数或管理员视角正常展示", async () => {
    const emptyPeopleCtx = makeContext({ isAdmin: false, canFullScope: false, people: [] });
    const { w: w1 } = mountPage({ context: emptyPeopleCtx });
    await flushPromises();
    expect(w1.find('[data-fmenu="lg:who"]').exists()).toBe(false);
    w1.unmount();

    const { w: w2 } = mountPage({ context: emptyPeopleCtx, filter: { who: "pooluser" } });
    await flushPromises();
    expect(w2.find('[data-fmenu="lg:who"]').exists()).toBe(true);
    w2.unmount();

    const { w: w3 } = mountPage({ context: makeContext({ isAdmin: true }) });
    await flushPromises();
    expect(w3.find('[data-fmenu="lg:who"]').exists()).toBe(true);
    w3.unmount();
  });

  it("独立组重排（A、B、A、C → B、A、C、A）无重复或错位记录", async () => {
    const rA1: RecordRow = { t: NOW - 10, kind: "host_down", host: "srv-a", msg: "drop-A1" };
    const rB1: RecordRow = { t: NOW - 20, kind: "dep", host: "srv-b", msg: "dep-B1" };
    const rA2: RecordRow = { t: NOW - 30, kind: "host_down", host: "srv-a", msg: "drop-A2" };
    const rC1: RecordRow = { t: NOW - 40, kind: "dep", host: "srv-c", msg: "dep-C1" };
    let seq = [rA1, rB1, rA2, rC1];
    const fetchFn: typeof fetch = async (url) => {
      if (String(url).includes("cats_only=1")) {
        return mkJson({ view: "key", cats: { link: 2, queue: 2 }, views: { key: 4, all: 4 } });
      }
      return mkJson({ view: "key", rows: seq, more: false, cats: null, views: null } satisfies RecordsResp);
    };
    const { w } = mountPage({ fetchFn, filter: {} });
    await flushPromises();
    expect(w.findAll(".rr").map((x) => x.text())).toHaveLength(4);
    expect(w.findAll(".rr").map((x) => x.text()).some((x) => x.includes("drop-A1"))).toBe(true);
    expect(w.findAll(".rr").map((x) => x.text()).some((x) => x.includes("drop-A2"))).toBe(true);

    seq = [
      { t: NOW - 5, kind: "dep", host: "srv-b", msg: "dep-B0" },
      rA1,
      { t: NOW - 25, kind: "dep", host: "srv-c", msg: "dep-C2" },
      rA2,
    ];
    await w.setProps({ filter: { q: "reordered" } });
    await flushPromises();
    const texts = w.findAll(".rr").map((x) => x.text());
    expect(texts).toHaveLength(4);
    expect(texts[0]).toContain("dep-B0");
    expect(texts[1]).toContain("drop-A1");
    expect(texts[2]).toContain("dep-C2");
    expect(texts[3]).toContain("drop-A2");
    w.unmount();
  });

  it("拖选文字时点击记录行不误导航；打开报告处置弹窗与筛选菜单后触发 fitPops", async () => {
    let isSelecting = true;
    const selectingSpy = vi.fn(() => isSelecting);
    const fitPopsSpy = vi.fn();
    const navSpy = vi.fn();
    const rows: RecordRow[] = [
      { t: NOW - 10, kind: "host_down", host: "srv-a", msg: "srv-a 掉线" },
      { t: NOW - 20, kind: "report", report_id: "R-fit-1", reporter: "amy", report_kind: "bug", msg: "界面错位" },
    ];
    const { w } = mountPage({ rows, navSpy, selectingSpy, fitPopsSpy });
    await flushPromises();

    // 有选区时点击行不导航，清空选区后正常打开详情抽屉
    await w.find(".rr").trigger("click");
    expect(selectingSpy).toHaveBeenCalled();
    expect(navSpy).not.toHaveBeenCalled();
    isSelecting = false;
    await w.find(".rr").trigger("click");
    expect(navSpy).toHaveBeenCalledWith("#/host-drw/srv-a");

    // 打开报告处置弹窗后 DOM 提交触发 fitPops，校验错误出现后再次触发 fitPops
    fitPopsSpy.mockClear();
    await w.find('[data-rtriage="open"][data-rid="R-fit-1"]').trigger("click");
    await nextTick();
    expect(fitPopsSpy).toHaveBeenCalledTimes(1);
    await w.find('[data-pop-field="issue"]').setValue("0");
    await w.find('[data-rtriage="save"][data-rid="R-fit-1"]').trigger("click");
    await nextTick();
    expect(fitPopsSpy.mock.calls.length).toBeGreaterThanOrEqual(2);

    // 打开筛选菜单后触发 fitPops
    fitPopsSpy.mockClear();
    await w.find('[data-fmenu="lg:cat"]').trigger("click");
    await nextTick();
    expect(fitPopsSpy).toHaveBeenCalledTimes(1);
    w.unmount();
  });

  it("保存报告处置优先调 patchReportTriage 同步宿主缓存；保留组件实例切语时状态选项即时更新", async () => {
    let curLang: Language = "zh-CN";
    const patchTriageSpy = vi.fn();
    const savedTriage = { status: "fixed" as const, issue: 42, note: "done", by: "boss", t: NOW };
    const savedSummary = { pending: 0, total: 1 };
    const rows: RecordRow[] = [
      { t: NOW - 10, kind: "report", report_id: "R-sync-1", reporter: "amy", report_kind: "bug", msg: "bug body" },
    ];
    const fetchFn: typeof fetch = async (url, init) => {
      const u = String(url);
      if (init?.method === "POST") {
        return mkJson({ rc: 0, out: "ok", report_id: "R-sync-1", report_ids: ["R-sync-1"], triage: savedTriage, reports_summary: savedSummary } satisfies ReportTriageResp);
      }
      if (u.includes("cats_only=1")) return mkJson({ view: "report", cats: { report: 1 }, views: { report: 1, all: 1 } });
      return mkJson({ view: "report", rows, more: false, cats: null, views: null } satisfies RecordsResp);
    };
    const dynStatuses = () => {
      const t = makeT(curLang);
      return [
        ["accepted", t("common.rt_accepted"), "warn"],
        ["fixed", t("common.rt_fixed"), "ok"],
      ] as const;
    };
    const bridge: OverviewHostBridge = {
      ...makeBridge("zh-CN", fetchFn),
      t: (k, p) => makeT(curLang)(k, p),
      lang: () => curLang,
      reportTriageEntries: () => dynStatuses(),
      reportTriageMeta: (st) => {
        const hit = dynStatuses().find(([k]) => k === st);
        return hit ? { label: hit[1], tone: hit[2] } : null;
      },
      reportTriageLabel: (st) => dynStatuses().find(([k]) => k === st)?.[1] ?? st,
      reportTriagePendingLabel: () => makeT(curLang)("common.rt_pending"),
      patchReportTriage: patchTriageSpy,
    };
    const w = mount(RecordsPage, {
      attachTo: document.body,
      props: { lang: "zh-CN", filter: { view: "report" }, context: makeContext(), bridge },
    });
    await flushPromises();

    // 打开弹窗确认中文，不卸载直接切换为英文
    await w.find('[data-rtriage="open"][data-rid="R-sync-1"]').trigger("click");
    await nextTick();
    expect(w.find('[data-rtst="accepted"]').text()).toBe(ZH_COMMON.rt_accepted);

    curLang = "en";
    await w.setProps({ lang: "en" });
    await nextTick();
    expect(w.find('[data-rtst="accepted"]').text()).toBe(EN_COMMON.rt_accepted);
    expect(w.find('[data-rtst="fixed"]').text()).toBe(EN_COMMON.rt_fixed);

    // 保存后同步调用 patchReportTriage
    await w.find('[data-rtst="fixed"]').trigger("click");
    await w.find('[data-rtriage="save"][data-rid="R-sync-1"]').trigger("click");
    await flushPromises();
    expect(patchTriageSpy).toHaveBeenCalledWith("R-sync-1", savedTriage, savedSummary);
    w.unmount();
  });

  it("列表请求忙碌期间宿主推进 reportsSummary 后自动补刷；项目链接放行修饰键点击", async () => {
    const rOld: RecordRow = { t: NOW - 10, kind: "report", report_id: "R-busy-1", reporter: "amy", msg: "pending bug" };
    let resolveFirst!: (resp: Response) => void;
    let listCalls = 0;
    const fetchFn: typeof fetch = async (url) => {
      if (String(url).includes("cats_only=1")) return mkJson({ view: "report", cats: { report: 1 }, views: { report: 1, all: 1 } });
      listCalls++;
      if (listCalls === 1) {
        return new Promise<Response>((res) => { resolveFirst = res; });
      }
      return mkJson({ view: "report", rows: [], more: false, cats: null, views: null } satisfies RecordsResp);
    };
    const { w } = mountPage({
      filter: { view: "report", pending: "1" },
      context: makeContext({ reportsSummary: { pending: 1, total: 1 } }),
      fetchFn,
    });
    expect(listCalls).toBe(1);
    await w.setProps({ context: makeContext({ reportsSummary: { pending: 0, total: 1 } }) });
    expect(listCalls).toBe(1);
    resolveFirst(mkJson({ view: "report", rows: [rOld], more: false, cats: null, views: null } satisfies RecordsResp));
    await flushPromises();
    expect(listCalls).toBe(2);
    expect(w.text()).not.toContain("pending bug");
    w.unmount();

    // 项目链接：Ctrl/Shift 保留浏览器默认行为，普通主键点击走站内导航
    const navSpy = vi.fn();
    const { w: wProj } = mountPage({
      rows: [{ t: NOW - 5, kind: "dep", host: "srv-a", project: "proj-a", msg: "dep" }],
      navSpy,
    });
    await flushPromises();
    const a = wProj.find('a[href="#/p/proj-a"]');
    const ctrlEv = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true, button: 0 });
    a.element.dispatchEvent(ctrlEv);
    expect(ctrlEv.defaultPrevented).toBe(false);
    expect(navSpy).not.toHaveBeenCalled();

    const plainEv = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    a.element.dispatchEvent(plainEv);
    expect(plainEv.defaultPrevented).toBe(true);
    expect(navSpy).toHaveBeenCalledWith("#/p/proj-a");
    wProj.unmount();
  });

  it("处置表单带 keep：点击外部不关闭也不丢失未保存草稿，按 Esc 或取消关闭", async () => {
    const { w } = mountPage({
      rows: [{ t: NOW - 10, kind: "report", report_id: "R-keep-1", reporter: "amy", report_kind: "bug", msg: "keep test" }],
    });
    await flushPromises();
    await w.find('[data-rtriage="open"][data-rid="R-keep-1"]').trigger("click");
    await nextTick();
    expect(w.find(".pop.keep").exists()).toBe(true);
    await w.find('[data-pop-field="note"]').setValue("未保存草稿");
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await nextTick();
    expect(w.find('[data-pop-field="note"]').exists()).toBe(true);
    expect((w.find('[data-pop-field="note"]').element as HTMLInputElement).value).toBe("未保存草稿");
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await nextTick();
    expect(w.find(".pop.keep").exists()).toBe(false);
    w.unmount();
  });

  it("项目筛选无双冒号/原始 key、项目链接与正文有空格、激活标签滚入可视区并收起悬浮提示", async () => {
    const hideTipSpy = vi.fn();
    const scrollSpy = vi.fn();
    const origScroll = (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView = scrollSpy;
    try {
      for (const lang of ["zh-CN", "en"] as const) {
        const bridge: OverviewHostBridge = {
          ...makeBridge(lang, async (u) => String(u).includes("cats_only=1")
            ? mkJson({ view: "key", cats: { link: 1 }, views: { key: 1, report: 1, all: 1 } })
            : mkJson({ view: "key", rows: [{ t: NOW - 10, kind: "dep", host: "srv-a", project: "proj-a", msg: "R-demo5" }], more: false, cats: null, views: null })),
          hideTip: hideTipSpy,
        };
        const w = mount(RecordsPage, {
          attachTo: document.body,
          props: { lang, filter: { view: "report" }, context: makeContext(), bridge },
        });
        await flushPromises();
        await nextTick();
        expect(scrollSpy).toHaveBeenCalledWith({ block: "nearest", inline: "nearest" });
        const projBtn = w.find('[data-fmenu="lg:project"]');
        expect(projBtn.attributes("aria-label")).not.toContain("member.");
        expect(projBtn.text()).not.toContain("：：");
        expect(projBtn.text()).not.toContain(": :");
        expect(projBtn.text()).toContain(lang === "zh-CN" ? "项目：" : "Project:");
        expect(w.find(".rr-x").text()).toContain("proj-a R-demo5");
        hideTipSpy.mockClear();
        await projBtn.trigger("click");
        expect(hideTipSpy).toHaveBeenCalled();
        w.unmount();
      }
    } finally {
      (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView = origScroll;
    }
  });

  it("375px 窄屏直进 #/records/reports 时 Teleport 与角标到位后将激活标签滚入可视区", async () => {
    const tabsEl = document.getElementById("v2-log-tabs")!;
    Object.defineProperty(tabsEl, "clientWidth", { configurable: true, value: 375 });
    Object.defineProperty(tabsEl, "scrollWidth", { configurable: true, value: 640 });
    tabsEl.scrollLeft = 0;
    tabsEl.getBoundingClientRect = () => ({ left: 0, right: 375, top: 0, bottom: 36, width: 375, height: 36, x: 0, y: 0, toJSON: () => ({}) });

    const origRect = HTMLElement.prototype.getBoundingClientRect;
    const origRaf = globalThis.requestAnimationFrame;
    const origCaf = globalThis.cancelAnimationFrame;
    const rafQueue: FrameRequestCallback[] = [];
    globalThis.requestAnimationFrame = (cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    };
    globalThis.cancelAnimationFrame = () => {};
    HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
      if (this === tabsEl) return { left: 0, right: 375, top: 0, bottom: 36, width: 375, height: 36, x: 0, y: 0, toJSON: () => ({}) };
      if (this.classList.contains("ftab") && this.classList.contains("on")) {
        const left = 430 - tabsEl.scrollLeft;
        return { left, right: left + 100, top: 0, bottom: 36, width: 100, height: 36, x: left, y: 0, toJSON: () => ({}) };
      }
      return origRect.call(this);
    };
    try {
      const bridge = makeBridge("zh-CN", async (u) => String(u).includes("cats_only=1")
        ? mkJson({ view: "report", cats: { report: 3 }, views: { key: 120, alerts: 40, ops: 18, report: 3, all: 220 } })
        : mkJson({ view: "report", rows: [], more: false, cats: null, views: null }));
      const w = mount(RecordsPage, {
        attachTo: document.body,
        props: { lang: "zh-CN", filter: { view: "report" }, context: makeContext(), bridge },
      });
      await flushPromises();
      await nextTick();
      while (rafQueue.length) {
        const cb = rafQueue.shift()!;
        cb(16);
      }
      const active = tabsEl.querySelector(".ftab.on") as HTMLElement;
      expect(active).toBeTruthy();
      expect(tabsEl.scrollLeft).toBeGreaterThanOrEqual(430 + 100 - 375 + 8);
      expect(tabsEl.scrollLeft).toBeLessThanOrEqual(640 - 375);
      w.unmount();
    } finally {
      HTMLElement.prototype.getBoundingClientRect = origRect;
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCaf;
    }
  });
});
