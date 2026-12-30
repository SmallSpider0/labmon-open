import type { RecordRow, RecordView, RecordsParams } from "../../../../labmon/types/api.generated";
import type { OpGroup, RecordsFilter, RecordsHostContext, SharedRecGroup, TranslateFn } from "../../bridge/types";

export const LOG_LIMIT = 200;
export const LOG_CATS_TTL_MS = 60000;

export const LOG_VIEWS: ReadonlyArray<readonly [RecordView, string]> = [
  ["key", "view_key"],
  ["alerts", "view_alerts"],
  ["ops", "view_ops"],
  ["report", "view_report"],
  ["all", "view_all"],
];

export const LOG_DAYS: ReadonlyArray<readonly [string, string]> = [
  ["", "days_all"],
  ["1", "24h"],
  ["7", "7d"],
  ["30", "30d"],
];

export const LOG_DAYS_LONG: Readonly<Record<string, string>> = {
  "1": "days_long_1",
  "7": "days_long_7",
  "30": "days_long_30",
};

export const RCAT_ICON: Readonly<Record<string, string>> = {
  link: "wifi",
  op: "cloud",
  config: "gear",
  lease: "hourglass",
  keepalive: "shield",
  disk: "db",
  sched: "zap",
  queue: "list",
  notify: "bell",
  board: "dash",
  report: "flag",
};

const FILTER_QUERY_KEYS = [
  "view",
  "cat",
  "host",
  "project",
  "scope",
  "who",
  "q",
  "days",
  "since",
  "to",
  "ncat",
  "nres",
  "pending",
] as const;

export const strField = (row: Readonly<Record<string, unknown>>, key: string): string => {
  const v = row[key];
  return typeof v === "string" ? v : v == null ? "" : String(v);
};

export const numField = (row: Readonly<Record<string, unknown>>, key: string): number | null => {
  const v = row[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
};

export function hostsOf(e: RecordRow): ReadonlyArray<string> {
  if (Array.isArray(e.hosts) && e.hosts.length) {
    return e.hosts.filter((h): h is string => typeof h === "string" && !!h);
  }
  return typeof e.host === "string" && e.host ? [e.host] : [];
}

export function rowKey(e: RecordRow): string {
  const r = e as Readonly<Record<string, unknown>>, nid = strField(r, "nid");
  return nid ? `${e.t}|${e.kind}|${nid}` : [e.t, e.kind, e.host || "", strField(r, "to"), strField(r, "category"), strField(r, "result"), strField(r, "code"), e.msg, e.detail || "", strField(r, "reason") || strField(r, "error")].join("|");
}

const compactCopy = (f: RecordsFilter): Record<string, string> => {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(f)) if (v) out[k] = v;
  return out;
};

export function filterKeyOf(f: RecordsFilter): string {
  return new URLSearchParams(compactCopy(f)).toString();
}

export function buildLogHref(f: RecordsFilter): string {
  const qs = filterKeyOf(f);
  return qs ? `#/log?${qs}` : "#/log";
}

export function effView(f: RecordsFilter): RecordView {
  const raw = f.view;
  if (raw === "key" || raw === "alerts" || raw === "ops" || raw === "report" || raw === "all") {
    return raw;
  }
  if (f.cat === "report") return "report";
  if (f.cat) return "all";
  return "key";
}

export function isReportView(f: RecordsFilter): boolean {
  return effView(f) === "report" && (!f.cat || f.cat === "report");
}

export function isPendingFilter(f: RecordsFilter): boolean {
  return /^(?:1|true)$/i.test((f.pending || "").trim());
}

export const computeSince = (f: RecordsFilter, serverSince?: number, nowMs = Date.now()): number =>
  typeof serverSince === "number" && serverSince > 0 ? serverSince
  : f.since ? (Number(f.since) > 0 ? Number(f.since) : 0)
  : f.days && Number(f.days) > 0 ? Math.max(0, Math.floor(nowMs / 60000) * 60 - Number(f.days) * 86400)
  : 0;

export function normalizeFilterPatch(cur: RecordsFilter, patch: Readonly<Record<string, string>>): Record<string, string> {
  const nxt = compactCopy(cur);
  for (const [k, v] of Object.entries(patch)) {
    if (v) nxt[k] = v;
    else delete nxt[k];
  }
  if ("pending" in patch && isReportView(cur)) {
    nxt.view = "report";
    delete nxt.cat;
  }
  if ("view" in patch && nxt.view !== "report") {
    delete nxt.pending;
  }
  if (nxt.view === "report" && nxt.cat === "report") {
    delete nxt.cat;
  }
  if (nxt.cat && !("view" in patch) && !nxt.view) {
    const eff = effView(cur);
    if (eff !== "all") nxt.view = eff;
  }
  if (!nxt.cat && nxt.view === "key") {
    delete nxt.view;
  }
  return nxt;
}

export function tabFilter(f: RecordsFilter, view: RecordView): Record<string, string> {
  const nxt = compactCopy(f);
  if (view === "key") delete nxt.view;
  else nxt.view = view;
  for (const k of ["cat", "to", "ncat", "nres", "pending"]) delete nxt[k];
  return nxt;
}

export function toRecordsParams(f: RecordsFilter, extra: { limit?: number; before?: number; catsOnly?: boolean }): RecordsParams {
  const out: RecordsParams = {};
  const keys = extra.catsOnly ? (["view", "cat", "host", "project", "scope", "who", "q", "days", "since"] as const) : FILTER_QUERY_KEYS;
  for (const k of keys) {
    const v = f[k];
    if (!v) continue;
    if (k === "view") {
      if (v === "key" || v === "alerts" || v === "ops" || v === "report" || v === "all") out.view = v;
    } else if (k === "days" || k === "since") {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) out[k] = n;
    } else out[k] = v;
  }
  if (extra.catsOnly) out.cats_only = "1";
  if (extra.limit != null) out.limit = extra.limit;
  if (extra.before != null) out.before = extra.before;
  return out;
}

export function mergeRows(
  existing: ReadonlyArray<RecordRow>,
  incoming: ReadonlyArray<RecordRow>,
  mode: "" | "new" | "old",
  pendingOn: boolean,
  minT: number,
): RecordRow[] {
  const replace = !mode || (mode === "new" && pendingOn);
  const combined = mode === "old" ? [...existing, ...incoming] : replace ? [...incoming] : [...incoming, ...existing];
  const seen = new Set<string>();
  const out: RecordRow[] = [];
  for (const e of combined) {
    if (minT && e.t < minT) continue;
    const k = rowKey(e);
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(e);
  }
  out.sort((a, b) => b.t - a.t);
  return out;
}

export type GroupedRecord =
  | { readonly type: "op"; readonly key: string; readonly op: OpGroup }
  | { readonly type: "rows"; readonly key: string; readonly rows: RecordRow[] };

export interface RenderRecordItem {
  /** 独立组唯一且稳定的渲染标识，避免与聚合匹配键 key 混淆。 */
  readonly rk: string;
  readonly item: GroupedRecord;
}

export function toRenderGroups(items: ReadonlyArray<SharedRecGroup>): RenderRecordItem[] {
  const seen = new Map<string, number>();
  const uniq = (base: string): string => {
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return n ? `${base}#${n}` : base;
  };
  return items.map((raw) => {
    if (raw.op) {
      const base = `op:${rowKey(raw.op.end || raw.op.start)}`;
      return { rk: uniq(base), item: { type: "op", key: base, op: raw.op } };
    }
    const first = raw.rows[0];
    const opId = first && first.kind === "project_maintenance" ? strField(first as Readonly<Record<string, unknown>>, "operation_id") : "";
    const base = first ? (opId ? `pm:${opId}` : `r:${rowKey(first)}`) : `g:${raw.k}`;
    return { rk: uniq(base), item: { type: "rows", key: raw.k, rows: raw.rows } };
  });
}

export interface DayGroup {
  readonly key: string;
  readonly rows: RecordRow[];
  readonly firstTs: number;
}

export function groupByDay(rows: ReadonlyArray<RecordRow>): DayGroup[] {
  const out: DayGroup[] = [];
  let curDay = "";
  let cur: { key: string; rows: RecordRow[]; firstTs: number } | null = null;
  for (const e of rows) {
    const day = new Date(e.t * 1000).toDateString();
    if (day !== curDay || !cur) {
      curDay = day;
      cur = { key: day, rows: [e], firstTs: e.t };
      out.push(cur);
    } else {
      cur.rows.push(e);
    }
  }
  return out;
}

export function recName(id: string, e: RecordRow | null, ctx: RecordsHostContext): string {
  return ctx.hostLabels[id] || (e?.who && ctx.serverIds.includes(id) ? e.who : ctx.hostHolders[id] || id);
}

export function recText(e: RecordRow, ctx: RecordsHostContext): string {
  const hs = hostsOf(e);
  if (hs.length !== 1) return e.msg;
  const id = hs[0] ?? "";
  const names = [id, e.who || "", ctx.hostHolders[id] || "", ctx.hostLabels[id] || ""].filter(Boolean);
  if (!names.length) return e.msg;
  const escaped = names.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp(`^(?:${escaped.join("|")})(?:\uff08[^\uff09]*\uff09)?\\s*`);
  return e.msg.replace(re, "") || e.msg;
}

export function recDest(e: RecordRow, ctx: RecordsHostContext, catOf: (kind: string) => string): string | null {
  const hs = hostsOf(e);
  if (hs.length === 1) {
    const id = hs[0] ?? "";
    const enc = encodeURIComponent(id);
    return ctx.hostIds.includes(id) ? `#/host-drw/${enc}` : ctx.serverIds.includes(id) ? `#/hosts/scm/srv/${enc}` : null;
  }
  if (!hs.length) {
    if (catOf(e.kind) === "keepalive" || /\u4fdd\u6d3b\u5b88\u62a4/.test(e.msg)) return "#/hosts/scm/auto";
    if (e.who && ctx.people.includes(e.who)) return `#/people/${encodeURIComponent(e.who)}`;
    if (e.project && ctx.visibleProjectIds.includes(e.project)) return `#/p/${encodeURIComponent(e.project)}`;
  }
  return null;
}

export interface SplitDetail {
  readonly full: string;
  readonly preview: string;
  readonly collapsible: boolean;
}

export function splitNotifyDetail(bodyDet: string): SplitDetail {
  if (!bodyDet) return { full: "", preview: "", collapsible: false };
  const lines = bodyDet.split("\n");
  const chars = Array.from(bodyDet);
  if (lines.length <= 2 && chars.length <= 120) {
    return { full: bodyDet, preview: bodyDet, collapsible: false };
  }
  const two = lines.slice(0, 2).join("\n");
  const twoChars = Array.from(two);
  const preview =
    twoChars.length > 120 ? `${twoChars.slice(0, 120).join("")}…` : lines.length > 2 ? `${two}…` : two;
  return { full: bodyDet, preview, collapsible: true };
}

export interface FilterChipItem {
  readonly key: string;
  readonly icon: string;
  readonly text: string;
}

export function buildFilterChips(
  f: RecordsFilter,
  ctx: {
    readonly t: TranslateFn;
    readonly ts: (sec: number) => string;
    readonly catLabel: (k: string) => string;
    readonly hostLabel: (id: string) => string;
    readonly projLabel: (id: string) => string;
    readonly accLabel: (id: string) => string;
    readonly pushCatLabel: (id: string) => string;
    readonly notifyResLabel: (id: string) => string;
  },
): FilterChipItem[] {
  const lm = (k: string, p?: Readonly<Record<string, unknown>>) => ctx.t(`member.home_log_${k}`, p);
  const sNum = f.since ? Number(f.since) : 0;
  const spec: ReadonlyArray<readonly [string, string, string | false]> = [
    ["cat", "list", !!f.cat && !(isReportView(f) && f.cat === "report") && ctx.catLabel(f.cat)],
    ["pending", "flag", isPendingFilter(f) && lm("pending_only")],
    ["days", "clock", !!f.days && lm(LOG_DAYS_LONG[f.days] ?? "days_long_n", LOG_DAYS_LONG[f.days] ? undefined : { n: f.days })],
    ["since", "clock", !!f.since && (sNum > 0 ? lm("since_from", { ts: ctx.ts(sNum) }) : `since=${f.since}`)],
    ["host", "server", !!f.host && ctx.hostLabel(f.host)],
    ["project", "list", !!f.project && ctx.projLabel(f.project)],
    ["scope", "users", f.scope === "all" && ctx.t("common.vscope_log_all")],
    ["who", "users", !!f.who && f.who],
    ["to", "users", !!f.to && ctx.accLabel(f.to)],
    ["ncat", "bell", !!f.ncat && ctx.pushCatLabel(f.ncat)],
    ["nres", "sliders", !!f.nres && ctx.notifyResLabel(f.nres)],
    ["q", "search", !!f.q && lm("quoted_q", { q: f.q })],
  ];
  const chips: FilterChipItem[] = [];
  for (const [key, icon, text] of spec) {
    if (text) chips.push({ key, icon, text });
  }
  return chips;
}

export function byName(a: string, b: string): number {
  return String(a).localeCompare(String(b), "en", { sensitivity: "base" });
}
