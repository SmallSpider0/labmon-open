<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, onUpdated, reactive, ref, watch } from "vue";
import type { Language, RecordRow as RecordRowData, RecordView, ReportTriage, ReportsSummary } from "../../../../labmon/types/api.generated";
import { type RecordsApiClient, createRecordsApiClient } from "../../api/client";
import type { OverviewHostBridge, RecordsFilter, RecordsHostContext } from "../../bridge/types";
import FilterMenu, { type FilterMenuOption } from "../../components/FilterMenu.vue";
import { createActiveTabScroller } from "../../utils/scrollActiveTab";
import RecordRow from "./RecordRow.vue";
import {
  LOG_DAYS,
  LOG_VIEWS,
  buildFilterChips,
  byName,
  effView,
  filterKeyOf,
  groupByDay,
  isReportView,
  normalizeFilterPatch,
  tabFilter,
  toRenderGroups,
} from "./model";
import { createRecordsStore } from "./store";

const props = defineProps<{
  lang: Language;
  filter: RecordsFilter;
  context: RecordsHostContext;
  bridge: OverviewHostBridge;
  reloadToken?: number;
}>();

const client: RecordsApiClient = props.bridge.apiClient ?? createRecordsApiClient({ onUnauthorized: props.bridge.onUnauthorized });
const t = (key: string, params?: Readonly<Record<string, unknown>>): string => props.bridge.t(key, params);
const lm = (k: string, p?: Readonly<Record<string, unknown>>): string => t(`member.home_log_${k}`, p);
const ico = (name: string): string => props.bridge.iconSvg?.(name) ?? "";
const fts = (sec: number): string => (props.bridge.ts ? props.bridge.ts(sec) : String(sec));
const mdTs = (sec: number): string => (props.bridge.tsMD ? props.bridge.tsMD(sec) : "");
const catLbl = (k: string, fb = ""): string => props.bridge.eventCatLabel?.(k, fb) ?? (fb || k);
const pcatLbl = (id: string): string => props.bridge.pushCatLabel?.(id) ?? id;
const nresLbl = (id: string): string => props.bridge.notifyResLabel?.(id) ?? id;

const rKeyOf = (row: RecordRowData): string => props.bridge.rowKey?.(row) ?? String(row.t);
const lPending = (f: RecordsFilter): boolean => props.bridge.logPending?.(f) ?? false;
const lHref = (f: RecordsFilter): string => props.bridge.logHref?.(f) ?? "#/log";
const store = createRecordsStore({ client, formatErr: (msg) => lm("load_err", { msg }), rowKey: rKeyOf, logPending: lPending });
const st = store.state;
const ctx = () => props.context;
const flt = () => props.filter;

const qText = ref(props.filter.q ?? "");
let qTimer: ReturnType<typeof setTimeout> | null = null;
const openMenuKey = ref("");
const openTriageRid = ref("");
const expandedKeys = reactive(new Set<string>());
const tabsTarget = ref<HTMLElement | null>(null);
const tabsFallback = ref<HTMLElement | null>(null);

const resolveTabsTarget = () => {
  const el = document.getElementById("v2-log-tabs");
  tabsTarget.value = el && el.isConnected ? el : null;
};

const topTabs = computed(() => {
  void props.lang;
  const f = flt(), eff = curEffView.value, repOn = isReport.value;
  return LOG_VIEWS.map(([view, lk]: readonly [RecordView, string]) => ({
    v: view, l: lm(lk), on: view === "report" ? repOn : !f.cat && eff === view,
    ct: st.views ? (st.views[view] ?? 0) : null, h: lHref(tabFilter(f, view)),
  }));
});

const onTabClick = (ev: MouseEvent, href: string) => {
  if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
  ev.preventDefault();
  props.bridge.nav(href);
};

const tabScroller = createActiveTabScroller();
const activeTabContainer = () => tabsTarget.value || tabsFallback.value;

const scrollActiveTab = () => {
  tabScroller.schedule(activeTabContainer());
};

onMounted(() => { resolveTabsTarget(); props.bridge.syncTopHeight?.(); scrollActiveTab(); });
onUpdated(() => props.bridge.syncTopHeight?.());
watch(() => flt(), resolveTabsTarget);

const fKey = computed(() => filterKeyOf(flt()));
const isNotify = computed(() => flt().cat === "notify");
const curEffView = computed(() => effView(flt()));
const isReport = computed(() => isReportView(flt()));
const viewsSig = computed(() => (st.views ? LOG_VIEWS.map(([v]) => st.views?.[v] ?? "").join(",") : ""));
watch([() => curEffView.value, () => isReport.value, () => tabsTarget.value, () => viewsSig.value, () => props.lang], scrollActiveTab);
const hasPending = computed(() => lPending(flt()));
const pendingOn = computed(() => isReport.value && hasPending.value);
const logKeepHelpHtml = computed(() => { void props.lang; return props.bridge.helpTipHtml?.("log_keep") ?? ""; });

const menuClose = () => { openMenuKey.value = ""; };
const mkMap = (rows: ReadonlyArray<readonly [string, string]>) => {
  const m = new Map<string, string>();
  for (const [k, val] of rows) if (k && !m.has(k)) m.set(k, val);
  return m;
};

const hostMap = computed(() =>
  mkMap([
    ...ctx().hosts.map((h) => [h.id, h.label] as const),
    ...Object.entries(ctx().hostHolders).map(([id, h]) => [id, h ? `${h} ${id}` : id] as const),
  ]),
);

const projMap = computed(() => {
  const pid = flt().project;
  const rows = ctx().projects.map((p) => [p.id, p.title || p.id] as const);
  if (pid) rows.push([pid, pid]);
  return mkMap(rows);
});

const accMap = computed(() => {
  const m = new Map<string, readonly [string, string]>();
  for (const a of ctx().accounts) {
    if (!a.name) continue;
    const low = a.name.toLowerCase();
    if (!m.has(low)) m.set(low, [a.name, a.person && a.person !== a.name ? lm("acc_person", { name: a.name, person: a.person }) : a.name]);
  }
  const to = flt().to;
  if (to) {
    const low = to.toLowerCase();
    m.set(low, [to, m.get(low)?.[1] ?? to]);
  }
  return m;
});

interface MenuDef {
  readonly k: string;
  readonly d: string;
  readonly v: string;
  readonly o: ReadonlyArray<FilterMenuOption>;
  readonly s: (val: string) => void;
}

const sortOpts = (rows: ReadonlyArray<readonly [string, string]>, allLbl: string): FilterMenuOption[] => [
  { value: "", label: allLbl },
  ...[...rows].sort((a, b) => byName(a[0], b[0])).map(([id, nm]) => ({ value: id, label: nm, search: `${id} ${nm}` })),
];

const activeMenus = computed<MenuDef[]>(() => {
  void props.lang;
  const f = flt(), c = ctx(), cats = st.cats;
  const catM: MenuDef = {
    k: "cat", d: "cat", v: f.cat || "", s: onCatSelect,
    o: [{ value: "", label: lm("cat_all") }, ...c.eventCats.filter(([k]) => !cats || (cats[k] ?? 0) > 0 || k === f.cat).map(([k, nm]) => ({ value: k, label: catLbl(k, nm), count: cats ? (cats[k] ?? 0) : null }))],
  };
  if (isNotify.value) {
    const out: MenuDef[] = [catM];
    if (c.isAdmin && accMap.value.size) out.push({ k: "to", d: "member", v: f.to || "", s: (v) => applyPatch({ to: v }), o: sortOpts([...accMap.value.values()], lm("member_all")) });
    const ncats = (props.bridge.pushCats?.(c.isAdmin) ?? []).map((x) => [x.id, x.label] as const);
    if (f.ncat && !ncats.some(([id]) => id === f.ncat)) ncats.push([f.ncat, pcatLbl(f.ncat)]);
    out.push({ k: "ncat", d: "ncat", v: f.ncat || "", s: (v) => applyPatch({ ncat: v }), o: [{ value: "", label: lm("ncat_all") }, ...ncats.map(([id, nm]) => ({ value: id, label: nm }))] });
    return out;
  }
  const out: MenuDef[] = isReport.value ? [] : [catM];
  const hosts = [...hostMap.value.entries()];
  if (f.host && !hostMap.value.has(f.host)) hosts.push([f.host, f.host]);
  out.push({ k: "host", d: "host", v: f.host || "", s: (v) => applyPatch({ host: v }), o: sortOpts(hosts, lm("host_all")) });
  if (projMap.value.size > 1 || f.project) out.push({ k: "project", d: "proj", v: f.project || "", s: (v) => applyPatch({ project: v }), o: sortOpts([...projMap.value.entries()], lm("proj_all")) });
  const people = [...c.people];
  if (f.who && !people.includes(f.who)) people.push(f.who);
  if (people.length) out.push({ k: "who", d: "member", v: f.who || "", s: (v) => applyPatch({ who: v }), o: [{ value: "", label: lm("who_all") }, ...people.sort(byName).map((name) => ({ value: name, label: name }))] });
  return out;
});

const daysSeg = computed(() => {
  void props.lang;
  const out = LOG_DAYS.map(([v, nm]) => [v, v ? nm : lm(nm)] as const);
  const cur = flt().days;
  if (cur && !out.some(([v]) => v === cur)) out.push([cur, lm("days_n", { n: cur })]);
  return out;
});

const chips = computed(() => { void props.lang; return buildFilterChips(flt(), { t, ts: fts, catLabel: (k) => catLbl(k), hostLabel: (id) => hostMap.value.get(id) ?? id, projLabel: (id) => projMap.value.get(id) ?? id, accLabel: (id) => accMap.value.get(id.toLowerCase())?.[1] ?? id, pushCatLabel: pcatLbl, notifyResLabel: nresLbl, isPending: hasPending.value }); });

const hasSubAny = computed(() => !!(flt().to || flt().ncat || flt().nres || hasPending.value));
const totalCountText = computed<string | null>(() => {
  if (st.stale) return null;
  const f = flt(), { rows, more, views, cats } = st;
  if (hasSubAny.value) return rows ? `${rows.length}${more ? "+" : ""}` : null;
  if (isReport.value) return views ? `${views.report ?? 0}` : cats ? `${cats.report ?? 0}` : null;
  if (f.cat) return cats ? `${cats[f.cat] ?? 0}` : null;
  return views ? `${views[curEffView.value] ?? 0}` : cats ? `${Object.values(cats).reduce((a, b) => a + b, 0)}` : null;
});

const hiddenWaits = computed(() => (flt().cat || !st.views ? 0 : Math.max(0, (st.views.all ?? 0) - (st.views.key ?? 0))));

const dayBlocks = computed(() => {
  void props.lang;
  if (!st.rows?.length) return [];
  const catOf = (kind: string) => props.bridge.eventKind?.(kind).cat ?? "board";
  return groupByDay(st.rows).map((blk) => {
    const d = new Date(blk.firstTs * 1000);
    return {
      key: blk.key,
      count: blk.rows.length,
      title: (d.toDateString() === new Date().toDateString() ? t("member.home_today_prefix") : "") + t("member.home_weekday_fmt", { md: mdTs(blk.firstTs), w: t(`member.home_weekday_${d.getDay()}`) }),
      groups: toRenderGroups(
        props.bridge.groupRecords
          ? props.bridge.groupRecords(blk.rows, catOf)
          : blk.rows.map((e) => ({ k: rKeyOf(e), rows: [e] })),
        rKeyOf,
      ),
    };
  });
});

interface SegDef {
  readonly cls: string;
  readonly role: "group" | "radiogroup";
  readonly aria: string;
  readonly k: string;
  readonly cur: string;
  readonly opts: ReadonlyArray<readonly [string, string]>;
  readonly s: (val: string) => void;
}

const segs = computed<SegDef[]>(() => {
  void props.lang;
  const f = flt();
  const out: SegDef[] = [
    { cls: "seg lgdays", role: "group", aria: lm("range_aria"), k: "days", cur: f.days || "", opts: daysSeg.value, s: (v) => applyPatch({ days: v }) },
  ];
  if (ctx().canFullScope) {
    out.push({
      cls: "seg lgscope vscope-seg", role: "radiogroup", aria: lm("scope_aria"), k: "scope", cur: f.scope === "all" ? "all" : "",
      opts: [["", t("common.vscope_log_default")], ["all", t("common.vscope_log_all")]],
      s: (v) => applyPatch({ scope: v }),
    });
  }
  if (isReport.value) {
    out.push({
      cls: "seg lgdays lgpend", role: "group", aria: lm("triage_aria"), k: "pending", cur: pendingOn.value ? "1" : "",
      opts: [["", lm("days_all")], ["1", lm("pending_only")]],
      s: (v) => applyPatch({ pending: v }),
    });
  }
  if (isNotify.value) {
    const entries = props.bridge.notifyResEntries?.() ?? [["sent", "sent"], ["suppressed", "suppressed"], ["failed", "failed"]];
    const opts: Array<readonly [string, string]> = [["", lm("days_all")], ...entries.map(([id, nm]) => [id, id === "failed" ? lm("nres_failed") : nm] as const)];
    if (f.nres && !opts.some(([v]) => v === f.nres)) opts.push([f.nres, nresLbl(f.nres)]);
    out.push({ cls: "seg lgdays lgnres", role: "group", aria: lm("status_aria"), k: "nres", cur: f.nres || "", opts, s: (v) => applyPatch({ nres: v }) });
  }
  return out;
});

const SUB_KEYS = ["q", "days", "since", "host", "who", "to", "ncat", "nres"] as const;
const hasReportSub = computed(() => { const f = flt(); return SUB_KEYS.some((k) => !!f[k]); });

function applyPatch(patch: Readonly<Record<string, string>>): void {
  if (qTimer) { clearTimeout(qTimer); qTimer = null; }
  if (!("q" in patch) || patch.q !== qText.value.trim()) qText.value = patch.q ?? flt().q ?? "";
  props.bridge.nav(lHref(normalizeFilterPatch(flt(), patch)));
}

function onSearchInput(ev: Event): void {
  qText.value = (ev.target as HTMLInputElement).value;
  if (qTimer) clearTimeout(qTimer);
  qTimer = setTimeout(() => { qTimer = null; applyPatch({ q: qText.value.trim() }); }, 300);
}

function onSearchKey(ev: KeyboardEvent): void {
  if (ev.key === "Enter" && !ev.isComposing) { ev.preventDefault(); applyPatch({ q: qText.value.trim() }); }
  else if (ev.key === "Escape" && qText.value) { ev.preventDefault(); qText.value = ""; applyPatch({ q: "" }); }
}

function onCatSelect(val: string): void {
  const ch: Record<string, string> = { cat: val };
  if (val !== "report") ch.pending = "";
  if (val === "notify") { ch.host = ""; ch.who = ""; }
  else { ch.to = ""; ch.ncat = ""; ch.nres = ""; }
  applyPatch(ch);
}

function onClearAll(): void {
  openMenuKey.value = openTriageRid.value = qText.value = "";
  if (qTimer) { clearTimeout(qTimer); qTimer = null; }
  props.bridge.nav(curEffView.value !== "key" ? lHref({ view: curEffView.value }) : "#/log");
}

const onTriageSaved = (p: { rid: string; triage: ReportTriage; summary: ReportsSummary }): void => {
  store.applyTriage(p.rid, p.triage, hasPending.value);
  st.repSig = JSON.stringify(p.summary);
  if (props.bridge.patchReportTriage) props.bridge.patchReportTriage(p.rid, p.triage, p.summary);
  else props.bridge.patchReportsSummary?.(p.summary);
};

function onLoadMore(): void {
  if (!st.rows?.length || st.busy) return;
  void store.load(flt(), "old", { generated: ctx().generated, reportsSummary: ctx().reportsSummary });
}

watch(() => flt().q, (q) => {
  const val = q ?? "";
  if (!qTimer && qText.value.trim() !== val.trim()) qText.value = val;
});

let pendingRefresh = false;
watch(
  [fKey, () => ctx().live, () => ctx().generated, () => JSON.stringify(ctx().reportsSummary ?? null), () => props.reloadToken ?? 0, () => st.busy],
  ([nextKey, live, nextGen, nextRepSig, nextReload, busy], prev) => {
    if (!live) return;
    if (!prev || nextReload !== prev[4]) {
      pendingRefresh = false;
      if (prev && nextReload !== prev[4]) store.clearEtags();
      void store.load(flt(), "", { generated: nextGen, reportsSummary: ctx().reportsSummary });
      return;
    }
    if (nextKey !== prev[0]) {
      pendingRefresh = false;
      openMenuKey.value = openTriageRid.value = "";
      void store.load(flt(), "", { generated: nextGen, reportsSummary: ctx().reportsSummary });
      return;
    }
    const needRep = (isReport.value || hasPending.value) && (nextRepSig !== prev[3] || pendingRefresh) && st.repSig !== nextRepSig;
    const needGen = (nextGen !== prev[2] || pendingRefresh) && st.gen !== nextGen;
    if (needGen || needRep) {
      if (busy) {
        pendingRefresh = true;
      } else {
        pendingRefresh = false;
        void store.load(flt(), "new", { generated: nextGen, reportsSummary: ctx().reportsSummary });
      }
    } else if (!busy && prev[5]) {
      pendingRefresh = false;
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => { if (qTimer) clearTimeout(qTimer); tabScroller.cancel(); store.dispose(); });
</script>

<template>
  <div v-if="!context.live" class="card"><div class="empty">{{ lm("need_serve") }}</div></div>
  <template v-else>
    <Teleport :to="tabsTarget || tabsFallback || 'body'" :disabled="!tabsTarget">
      <a v-for="tb in topTabs" :key="tb.v" class="ftab" :class="{ on: tb.on }" :href="tb.h" @click="onTabClick($event, tb.h)">{{ tb.l }}<span v-if="tb.ct != null" class="ct">{{ tb.ct }}</span></a>
    </Teleport>
    <div v-if="!tabsTarget" ref="tabsFallback" class="ftabs lgtabs" />
    <div class="lgbar-wrap">
      <div class="lgbar">
        <label class="lgq">
          <span v-html="ico('search')" />
          <input id="lgq" type="search" :value="qText" :placeholder="lm(isNotify ? 'search_notify' : isReport ? 'search_report' : 'search_default')" :aria-label="lm('search_aria')" autocomplete="off" @input="onSearchInput" @keydown="onSearchKey" />
        </label>
        <div v-for="sg in segs" :key="sg.k" :class="sg.cls" :role="sg.role" :aria-label="sg.aria">
          <button v-for="[v, nm] in sg.opts" :key="v" type="button" :role="sg.role === 'radiogroup' ? 'radio' : undefined" :class="{ on: sg.cur === v }" :data-lg="sg.k" :data-v="v" :aria-checked="sg.role === 'radiogroup' ? sg.cur === v : undefined" :aria-pressed="sg.role === 'group' ? sg.cur === v : undefined" @click="sg.s(v)">{{ nm }}</button>
        </div>
        <FilterMenu
          v-for="m in activeMenus"
          :key="m.k"
          :menu-key="`lg:${m.k}`"
          :dim-attr="m.k"
          :prefix="lm(`${m.d}_prefix`)"
          :all-label="lm('days_all')"
          :value="m.v"
          :options="m.o"
          :open="openMenuKey === `lg:${m.k}`"
          :lang="lang"
          :t="t"
          :aria-label="lm(`${m.k === 'project' ? 'proj' : m.k}_aria`)"
          :search-placeholder="lm(`${m.d}_search`)"
          :on-toggle="(k) => { openTriageRid = ''; openMenuKey = openMenuKey === k ? '' : k; }"
          :on-close="menuClose"
          :on-select="m.s"
          :on-fit-pops="bridge.fitPops"
          :on-hide-tip="bridge.hideTip"
        />
        <span class="sp" />
        <span class="sm mut nw"><template v-if="totalCountText != null">{{ lm("total_cnt", { n: totalCountText }) }}</template><span v-if="logKeepHelpHtml" v-html="logKeepHelpHtml" /></span>
      </div>
    </div>
    <div v-if="chips.length" class="lgon">
      <span class="sm mut">{{ lm("filter_lbl") }}</span>
      <button v-for="ch in chips" :key="ch.key" type="button" class="lgchip" data-lg="rm" :data-k="ch.key" :aria-label="lm('rm_filter', { text: ch.text })" @click="applyPatch(ch.key === 'cat' ? { cat: '', to: '', ncat: '', nres: '' } : { [ch.key]: '' })"><span v-html="ico(ch.icon)" />{{ ch.text }}<span v-html="ico('x')" /></button>
      <button type="button" class="lglink" data-lg="clear" @click="onClearAll">{{ lm("clear_all") }}</button>
    </div>
    <div v-if="hiddenWaits > 0 && !st.stale && (curEffView === 'key' || curEffView === 'all')" class="lgnote">
      <span class="sm mut">{{ lm(curEffView === 'key' ? 'hidden_waits' : 'showing_waits', { n: hiddenWaits }) }}</span>
      <button type="button" class="lglink" data-lg="view" :data-v="curEffView === 'key' ? 'all' : 'key'" @click="applyPatch({ view: curEffView === 'key' ? 'all' : 'key' })">{{ lm(curEffView === 'key' ? 'view_all_raw' : 'back_key') }}</button>
    </div>
    <div class="card rlog" :class="{ stale: st.stale }">
      <div v-if="!st.rows" class="empty">{{ lm("loading") }}</div>
      <template v-else>
        <div v-if="!st.rows.length" class="empty" style="padding: 14px 0">
          <template v-if="pendingOn && !hasReportSub">{{ lm("empty_pending") }}<button type="button" class="lglink" data-lg="pending" data-v="" @click="applyPatch({ pending: '' })">{{ lm("view_all_reports") }}</button></template>
          <template v-else-if="isReport && !pendingOn && !hasReportSub">{{ lm("empty_reports") }}</template>
          <template v-else-if="hiddenWaits > 0 && curEffView === 'key'">{{ lm("empty_key_waits", { n: hiddenWaits }) }}</template>
          <template v-else>{{ lm(fKey ? "empty_filtered" : "empty") }}</template>
        </div>
        <div id="lglist" data-own>
          <section v-for="blk in dayBlocks" :key="blk.key" class="lgblk" :data-mk="`d:${blk.key}`">
            <div class="lgday"><b>{{ blk.title }}</b><span class="sm mut">{{ lm("day_cnt", { n: blk.count }) }}</span></div>
            <div class="rl">
              <RecordRow v-for="entry in blk.groups" :key="entry.rk" :item="entry.item" :show-host="!filter.host" :lang="lang" :context="context" :bridge="bridge" :client="client" :expanded-keys="expandedKeys" :open-triage-rid="openTriageRid" :on-expand="(k) => expandedKeys.has(k) ? expandedKeys.delete(k) : expandedKeys.add(k)" :on-host="(hid) => applyPatch({ host: hid })" :on-to="(acc) => applyPatch({ view: '', cat: 'notify', to: acc, host: '', who: '' })" :on-triage="(rid) => { openMenuKey = ''; openTriageRid = rid && openTriageRid !== rid ? rid : ''; }" :on-saved="onTriageSaved" />
            </div>
          </section>
        </div>
        <div v-if="st.more" class="lgmore"><button type="button" class="btn" data-lg="more" :disabled="st.busy" @click="onLoadMore">{{ lm(st.busy ? "loading" : "load_more") }}</button></div>
        <div v-if="st.err" class="rn-err">{{ st.err }}</div>
      </template>
    </div>
  </template>
</template>
