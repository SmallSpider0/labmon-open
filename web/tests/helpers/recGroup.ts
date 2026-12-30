import { readFileSync } from "node:fs";
import path from "node:path";
import vm from "node:vm";
import type { RecordRow } from "../../../labmon/types/api.generated";
import type { RecordsFilter, RecordsHostContext, SharedRecGroup, SplitDetail } from "../../src/bridge/types";

const CORE_JS_PATH = path.resolve(__dirname, "../../../labmon/overview_js/core.js");

export interface CoreRecHelpers {
  readonly logPending: (f: RecordsFilter) => boolean;
  readonly logHref: (f: RecordsFilter) => string;
  readonly rowKey: (row: RecordRow) => string;
  readonly hostsOf: (row: RecordRow) => ReadonlyArray<string>;
  readonly recGroup: (
    rows: ReadonlyArray<RecordRow>,
    catOf?: (kind: string) => string,
  ) => ReadonlyArray<SharedRecGroup>;
  readonly recName: (id: string, row: RecordRow | null) => string;
  readonly recText: (row: RecordRow) => string;
  readonly recDest: (row: RecordRow) => string | null;
  readonly splitNotifyDetail: (bodyDet: string) => SplitDetail;
}

function readSnippet(): string {
  const src = readFileSync(CORE_JS_PATH, "utf8");
  const start = src.indexOf("const logPending =");
  const end = src.indexOf("const LANOFF =");
  if (start < 0 || end <= start) {
    throw new Error("未在 labmon/overview_js/core.js 中找到记录共享函数片段");
  }
  return src.slice(start, end);
}

/** 直接从 labmon/overview_js/core.js 加载记录展示唯一实现，避免测试复制业务规则。 */
export function loadCoreRecHelpers(
  hostCtx?: () => RecordsHostContext,
  catOfFn?: (kind: string) => string,
): CoreRecHelpers {
  const snippet = readSnippet();
  const getCtx: () => RecordsHostContext = hostCtx ?? (() => ({
    live: true,
    isAdmin: false,
    canFullScope: false,
    generated: 0,
    currentHash: "#/log",
    reportsSummary: null,
    hosts: [],
    hostIds: [],
    serverIds: [],
    hostLabels: {},
    hostHolders: {},
    eventCats: [],
    projects: [],
    visibleProjectIds: [],
    projectColors: {},
    accounts: [],
    people: [],
    opNames: {},
  }));
  const D: Record<string, unknown> = {};
  const syncD = () => {
    const c = getCtx();
    D.generated = c.generated;
    D.hosts = c.hosts.map((h) => ({ id: h.id, label: h.label }));
    D.fleet = {
      servers: c.serverIds.map((id) => ({ id, holder: c.hostHolders[id] ?? "" })),
      mine: [],
    };
  };
  syncD();
  const ctx = vm.createContext({
    D,
    URLSearchParams,
    DH: {
      host: (id: string) => `#/host-drw/${encodeURIComponent(id)}`,
      srv: (id: string) => `#/hosts/scm/srv/${encodeURIComponent(id)}`,
      person: (n: string) => `#/people/${encodeURIComponent(n)}`,
      auto: () => "#/hosts/scm/auto",
    },
    eventKindMeta: (k: string) => ["", "mute", catOfFn ? catOfFn(k) : "board"],
    fops: () => ({ people: Object.fromEntries(getCtx().people.map((p) => [p, {}])) }),
    visibleProject: (pid: string | null | undefined) => !!pid && getCtx().visibleProjectIds.includes(pid),
    __syncD: syncD,
  });
  vm.runInContext(
    `${snippet}\nthis.__helpers = {
      logPending: (f) => logPending(f),
      logHref: (f) => logHref(f),
      rowKey: (e) => rowKey(e),
      hostsOf: (e) => hostsOf(e),
      recGroup: (rows, catOf) => recGroup(rows, catOf, rowKey),
      recName: (id, e) => { __syncD(); return recName(id, e); },
      recText: (e) => { __syncD(); return recText(e); },
      recDest: (e) => { __syncD(); return recDest(e); },
      splitNotifyDetail: (body) => splitNotifyDetail(body),
    };`,
    ctx,
    { filename: "overview_js/core.js#recHelpers" },
  );
  return ctx.__helpers as CoreRecHelpers;
}

export function loadCoreRecGroup() {
  return loadCoreRecHelpers().recGroup;
}
