import { reactive } from "vue";
import type {
  RecordCounts,
  RecordRow,
  RecordView,
  ReportTriage,
  ReportsSummary,
} from "../../../../labmon/types/api.generated";
import type { RecordsApiClient } from "../../api/client";
import type { RecordsFilter } from "../../bridge/types";
import {
  LOG_CATS_TTL_MS,
  LOG_LIMIT,
  computeSince,
  filterKeyOf,
  mergeRows,
  toRecordsParams,
} from "./model";

export interface RecordsState {
  key: string;
  rows: RecordRow[] | null;
  cats: RecordCounts | null;
  views: RecordCounts | null;
  view: RecordView | null;
  since: number;
  catsAt: number;
  more: boolean;
  busy: boolean;
  catsBusy: boolean;
  stale: boolean;
  err: string | null;
  gen: number;
  repSig: string;
}

export interface CreateRecordsStoreOptions {
  readonly client: RecordsApiClient;
  readonly formatErr: (msg: string) => string;
  readonly rowKey?: (row: RecordRow) => string;
  readonly logPending?: (f: RecordsFilter) => boolean;
  readonly now?: () => number;
}

export function createRecordsStore(options: CreateRecordsStoreOptions) {
  const nowFn = options.now ?? (() => Date.now());
  const rowKeyFn = options.rowKey ?? ((row: RecordRow) => String(row.t));
  const pendingFn = options.logPending ?? (() => false);
  const etags = new Map<string, string>();
  let listSeq = 0;
  let catsSeq = 0;
  let listCtl: AbortController | null = null;
  let catsCtl: AbortController | null = null;
  let disposed = false;

  const state = reactive<RecordsState>({
    key: "",
    rows: null,
    cats: null,
    views: null,
    view: null,
    since: 0,
    catsAt: 0,
    more: false,
    busy: false,
    catsBusy: false,
    stale: false,
    err: null,
    gen: 0,
    repSig: "",
  });

  function dispose(): void {
    disposed = true;
    listCtl?.abort();
    catsCtl?.abort();
    listCtl = catsCtl = null;
  }

  async function loadCats(f: RecordsFilter, force: boolean, expectedKey: string): Promise<void> {
    if (disposed) return;
    const params = toRecordsParams(f, { catsOnly: true });
    const cacheKey = `c:${filterKeyOf(f)}`;
    if (force) etags.delete(cacheKey);
    catsCtl?.abort();
    const ctl = new AbortController();
    catsCtl = ctl;
    const seq = ++catsSeq;
    state.catsBusy = true;
    try {
      const res = await options.client.getRecords(params, {
        etag: etags.get(cacheKey),
        signal: ctl.signal,
      });
      if (disposed || state.key !== expectedKey || seq !== catsSeq) return;
      if (!res.ok) return;
      if (res.etag) etags.set(cacheKey, res.etag);
      state.catsAt = nowFn();
      if (res.status === 200) {
        if (res.data.cats) state.cats = res.data.cats;
        if (res.data.views) state.views = res.data.views;
      }
    } finally {
      if (seq === catsSeq) {
        if (catsCtl === ctl) catsCtl = null;
        state.catsBusy = false;
      }
    }
  }

  async function load(
    f: RecordsFilter,
    mode: "" | "new" | "old",
    meta?: { generated?: number; reportsSummary?: ReportsSummary | null },
  ): Promise<void> {
    if (disposed) return;
    const nextKey = filterKeyOf(f);
    const pendingOn = pendingFn(f);
    const replace = !mode || (mode === "new" && pendingOn);
    if (mode === "old" && (!state.rows || !state.rows.length)) return;
    const isSwitch = !mode && state.key !== nextKey;
    if (!mode) {
      state.key = nextKey;
      if (isSwitch) {
        state.stale = !!state.rows;
        state.cats = state.views = null;
        state.catsAt = 0;
        state.more = false;
      }
      state.err = null;
    }
    const curKey = state.key;
    const params = toRecordsParams(f, {
      limit: LOG_LIMIT,
      before: mode === "old" && state.rows?.length ? (state.rows[state.rows.length - 1]?.t ?? 0) + 1 : undefined,
    });
    const listCacheKey = mode === "old" ? `o:${curKey}:${params.before ?? ""}` : `l:${curKey}`;
    if (!mode) etags.delete(listCacheKey);

    const hasCats = !!(state.cats || state.views);
    const wantCats =
      !mode ||
      (mode === "new" && !state.catsBusy && (!hasCats || nowFn() - state.catsAt >= LOG_CATS_TTL_MS));

    listCtl?.abort();
    const ctl = new AbortController();
    listCtl = ctl;
    const seq = ++listSeq;
    state.busy = true;
    if (meta?.generated !== undefined) state.gen = meta.generated;
    if (meta && "reportsSummary" in meta) state.repSig = JSON.stringify(meta.reportsSummary ?? null);

    const listPromise = options.client.getRecords(params, {
      etag: mode === "old" ? undefined : etags.get(listCacheKey),
      signal: ctl.signal,
    });
    if (wantCats) void loadCats(f, !mode || !hasCats, curKey);
    try {
      const res = await listPromise;
      if (disposed || state.key !== curKey || seq !== listSeq) return;
      if (!res.ok) {
        if (!("aborted" in res && res.aborted)) {
          state.err = options.formatErr(res.error);
          if (!state.rows) state.rows = [];
        }
        return;
      }
      if (res.status === 304) {
        const minT = computeSince(f, undefined, nowFn());
        if (minT && state.rows?.some((e) => e.t < minT)) {
          state.rows = state.rows.filter((e) => e.t >= minT);
          state.since = minT;
        }
      } else {
        if (res.etag && mode !== "old") etags.set(listCacheKey, res.etag);
        if (!("rows" in res.data) || !res.data.rows) return;
        const body = res.data;
        const minT = computeSince(f, body.since, nowFn());
        state.rows = mergeRows(state.rows ?? [], body.rows, mode, pendingOn, minT, rowKeyFn);
        state.since = minT;
        if (mode !== "new" || replace) state.more = !!body.more;
        if (body.view) state.view = body.view;
        if (body.cats) { state.cats = body.cats; state.catsAt = nowFn(); }
        if (body.views) state.views = body.views;
      }
      state.err = null;
    } finally {
      if (seq === listSeq) {
        if (listCtl === ctl) listCtl = null;
        state.busy = state.stale = false;
      }
    }
  }

  function applyTriage(rid: string, triage: ReportTriage, pendingOn: boolean): void {
    if (!state.rows) return;
    state.rows = pendingOn
      ? state.rows.filter((r) => !(r.kind === "report" && r.report_id === rid))
      : state.rows.map((r) => (r.kind === "report" && r.report_id === rid ? { ...r, triage } : r));
  }

  return { state, load, loadCats, applyTriage, clearEtags: () => etags.clear(), dispose };
}

export type RecordsStore = ReturnType<typeof createRecordsStore>;
