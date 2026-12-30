<script setup lang="ts">
import { computed } from "vue";
import type { Language, RecordRow, ReportTriage, ReportsSummary } from "../../../../labmon/types/api.generated";
import type { RecordsApiClient } from "../../api/client";
import type { OverviewHostBridge, RecordsHostContext } from "../../bridge/types";
import ReportTriagePopover from "./ReportTriagePopover.vue";
import { type GroupedRecord, RCAT_ICON, numField, strField } from "./model";

const props = defineProps<{
  item: GroupedRecord;
  showHost: boolean;
  lang: Language;
  context: RecordsHostContext;
  bridge: OverviewHostBridge;
  client: RecordsApiClient;
  expandedKeys: ReadonlySet<string>;
  openTriageRid: string;
  onExpand: (key: string) => void;
  onHost: (hostId: string) => void;
  onTo: (account: string) => void;
  onTriage: (rid: string) => void;
  onSaved: (payload: { rid: string; triage: ReportTriage; summary: ReportsSummary }) => void;
}>();

const b = props.bridge;
const t = b.t;
const tm = (s: number) => b.tsHM?.(s) ?? "";
const fts = (s: number) => b.ts?.(s) ?? "";
const ico = (n: string) => b.iconSvg?.(n) ?? "";
const evk = (k: string) => b.eventKind?.(k) ?? { label: k, tone: "mute", cat: "board" };
const primary = computed<RecordRow>(() => (props.item.type === "op" ? props.item.op.start : (props.item.rows[0] as RecordRow)));
const rKeyOf = (e: RecordRow) => b.rowKey?.(e) ?? String(e.t);
const hOf = (e: RecordRow) => b.hostsOf?.(e) ?? [];
const rKey = computed(() => {
  if (props.item.type === "op") return rKeyOf(props.item.op.end || props.item.op.start);
  const e = primary.value;
  return (e.kind === "project_maintenance" && strField(e as Readonly<Record<string, unknown>>, "operation_id")) || rKeyOf(e);
});
const open = computed(() => props.expandedKeys.has(rKey.value));
const rName = (hid: string, e: RecordRow | null) => b.recName?.(hid, e) ?? hid;
const rText = (e: RecordRow) => b.recText?.(e) ?? e.msg;
const sDetail = (body: string) => b.splitNotifyDetail?.(body) ?? { full: body, preview: body, collapsible: false };
const href = computed(() => {
  const dest = b.recDest?.(primary.value) ?? null;
  return dest && dest !== props.context.currentHash ? dest : null;
});
const isDrw = computed(() => !!href.value && /^#\/(?:host-drw|hosts\/scm|people)\//.test(href.value));
const visProj = (pid: string | null | undefined): pid is string => !!pid && props.context.visibleProjectIds.includes(pid);
const projCol = (pid: string) => props.context.projectColors[pid] || "var(--muted)";

const v = computed(() => {
  void props.lang;
  const e = primary.value, raw = e as Readonly<Record<string, unknown>>, c = props.context;
  const rows = props.item.type === "op" ? props.item.op.rows : props.item.rows;
  if (props.item.type === "op") {
    const { start, end } = props.item.op;
    const rn = start.msg.replace(/^\u5f00\u59cb/, "").split("\uff1a")[0] ?? "";
    const em = end ? evk(end.kind) : { label: t("member.sh_rec_in_prog"), tone: "warn", cat: "op" };
    return {
      m: "op" as const, tm: tm(start.t), tn: em.tone, cls: "", cat: "op", lbl: b.fleetOpLabel?.(strField(start as Readonly<Record<string, unknown>>, "op") || rn, c.opNames) || rn,
      bdg: { t: em.label, c: `b-${em.tone}` }, txt: "", det: end ? end.msg.slice(end.msg.indexOf(rn) + rn.length).replace(/^\uff08[^\uff09]*\uff09/, "").replace(/^\u5b8c\u6210\uff1a?/, "") : "",
      kids: [...rows].reverse(), more: t("member.sh_rec_items_n", { n: rows.length }), hs: props.showHost ? hOf(start) : [], p: null as string | null,
    };
  }
  const em = evk(e.kind);
  if (e.kind === "notify" || e.kind === "session_notify") {
    const [nl, nt] = b.notifyResultMeta?.(raw) ?? [strField(raw, "result") || em.label, em.tone];
    const cid = b.notifyCategoryOf?.(raw) ?? strField(raw, "category");
    const sev = strField(raw, "severity");
    const ch = strField(raw, "channel");
    const cnt = numField(raw, "count") ?? 1;
    const rd = (e.detail || "").trim();
    const rt = strField(raw, "title").trim();
    const tt = rt && rt !== "labmon" ? rt : "";
    const en = props.lang === "en";
    const sm = b.notifySummaryText?.(raw) ?? e.msg;
    const body = en ? (tt && rd && tt !== rd ? `${tt} — ${rd}` : tt || rd) : tt ? rd : rd.includes("\n") ? rd.split("\n").slice(1).join("\n").trim() : "";
    return {
      m: "notify" as const, tm: tm(e.t), tn: nt, cls: sev === "info" && nt === "ok" ? "rr-info" : "", cat: "notify", lbl: nl,
      sev: sev === "urgent" ? { t: t("common.notify_sev_urgent"), c: "b-bad tag-sm" } : sev === "info" ? { t: t("common.notify_sev_info"), c: "b-mute tag-sm" } : null,
      cid, cl: b.pushCatLabel?.(cid) ?? cid, ch: ch ? (b.notifyChanLabel?.(ch) ?? ch) : "", cnt: cnt > 1 ? cnt : 0,
      to: c.isAdmin ? strField(raw, "to") : "", txt: en ? sm : tt || rd.split("\n")[0] || sm || rText(e),
      why: b.notifyReasonText?.(raw) ?? "", sd: sDetail(body), hs: [] as ReadonlyArray<string>, p: e.project || null, kids: null,
    };
  }
  if (e.kind === "project_maintenance") {
    const mm = b.maintenanceMeta?.(raw) ?? { title: em.label, label: em.label, tone: em.tone };
    return {
      m: "maint" as const, tm: tm(e.t), tn: mm.tone, cls: "", cat: em.cat, lbl: mm.title, bdg: { t: mm.label, c: `b-${mm.tone} tag-sm` },
      txt: b.maintenanceText?.(raw) ?? e.msg, det: b.maintenanceDetail?.(raw) ?? (e.detail || ""), hs: props.showHost ? hOf(e) : [], p: e.project || null, kids: null,
    };
  }
  const txt = rText(e), rep = e.kind === "report", n = rows.length, occ = rep ? numField(raw, "occurred") : null;
  const tr = rep ? (raw.triage as ReportTriage | undefined) : undefined;
  const rk = rep ? strField(raw, "report_kind") : "";
  return {
    m: rep ? ("report" as const) : ("gen" as const), tm: tm(e.t), tn: em.tone, cls: rep ? "rr-report" : "", cat: em.cat, lbl: txt.startsWith(em.label) ? "" : em.label,
    txt, det: [occ != null ? t("member.sh_rec_occurred", { ts: fts(occ) }) : "", e.detail || ""].filter(Boolean).join("\n"),
    hs: props.showHost ? hOf(e) : [], p: e.project || null,
    kids: n > 1 ? rows : null, more: n > 1 ? t("member.sh_rec_repeat", { n, ts: tm((rows[n - 1] ?? e).t) }) : "",
    rid: rep ? strField(raw, "report_id") : "", rkm: rk ? b.reportKindMeta?.(rk) ?? null : null,
    tr, trm: tr?.status ? b.reportTriageMeta?.(tr.status) ?? null : null,
    trw: tr && (tr.by || tr.t) ? [tr.by || "", tr.t ? fts(tr.t) : ""].filter(Boolean).join(" · ") : "",
  };
});

const kidRows = computed(() => {
  void props.lang;
  return (v.value.kids ?? []).map((kid, idx) => {
    const em = evk(kid.kind);
    return {
      k: `${idx}:${rKeyOf(kid)}`,
      tm: tm(kid.t),
      c: `var(--${em.tone === "mute" ? "muted" : em.tone})`,
      lbl: kid.msg.startsWith(em.label) ? "" : em.label,
      msg: kid.msg,
      det: kid.detail || "",
    };
  });
});

function onAct(ev: Event): void {
  if (href.value && !(ev.target as HTMLElement | null)?.closest?.("button, a, input, .popw") && !b.selecting?.()) b.nav(href.value);
}

function onProjClick(ev: MouseEvent, pid: string): void {
  if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
  ev.preventDefault();
  b.nav(`#/p/${encodeURIComponent(pid)}`);
}
</script>

<template>
  <div class="rr" :class="[v.tn, v.tn === 'mute' ? 'dim' : '', v.cls]" :data-mk="`r:${rKey}`" :data-go="href && !isDrw ? href : undefined" :data-drw="isDrw ? href : undefined" :tabindex="href ? 0 : undefined" :role="href ? 'link' : undefined" @click="onAct" @keydown="(e: KeyboardEvent) => e.key === 'Enter' && e.target === e.currentTarget && href && b.nav(href)">
    <span class="rr-tm">{{ v.tm }}</span>
    <span class="rr-ic" v-html="ico(RCAT_ICON[v.cat] || 'list')" />
    <div class="rr-b">
      <div class="rr-m">
        <span v-if="v.lbl" class="rr-k">{{ v.lbl }}</span>
        <button v-if="v.m === 'notify' && v.to" type="button" class="rchip" :data-rto="v.to" :data-tip="t('member.sh_rec_to_tip', { to: v.to })" @click.stop="onTo(v.to)">→ {{ v.to }}</button>
        <button v-for="hid in v.hs" :key="hid" type="button" class="rchip" :data-rf="hid" :data-tip="t('member.sh_rec_host_tip', { name: rName(hid, primary), id: hid })" @click.stop="onHost(hid)">{{ rName(hid, primary) }}</button>
        <span class="rr-x">
          <template v-if="v.p">
            <span class="nw"><span class="dot" :style="{ background: projCol(v.p) }" /><a v-if="visProj(v.p)" :href="`#/p/${encodeURIComponent(v.p)}`" @click.stop="onProjClick($event, v.p)">{{ v.p }}</a><span v-else>{{ v.p }}</span></span>
            <span v-if="v.txt"> </span>
          </template>{{ v.txt }}
        </span>
        <span v-if="v.m === 'op' || v.m === 'maint'" class="badge" :class="v.bdg.c">{{ v.bdg.t }}</span>
        <template v-if="v.m === 'notify'">
          <span v-if="v.sev" class="badge" :class="v.sev.c">{{ v.sev.t }}</span>
          <span class="badge b-ncat" :data-ncat="v.cid">{{ v.cl }}</span>
          <span v-if="v.ch" class="badge b-mute">{{ v.ch }}</span>
          <span v-if="v.cnt" class="rr-n rr-cnt">{{ t("common.notify_merged_n", { n: v.cnt }) }}</span>
        </template>
        <template v-if="v.m === 'report'">
          <span v-if="v.rkm" class="badge" :class="`b-${v.rkm.tone}`">{{ v.rkm.label }}</span>
          <ReportTriagePopover v-if="context.isAdmin && context.live && v.rid" :report-id="v.rid" :current="v.tr" :open="openTriageRid === v.rid" :lang="lang" :bridge="b" :client="client" :on-toggle="onTriage" :on-saved="onSaved" />
        </template>
        <button v-if="v.kids" type="button" class="rr-n" :class="{ on: open }" :data-rexp="rKey" :aria-expanded="open" @click.stop="onExpand(rKey)">{{ v.more }}<span v-html="ico('chev')" /></button>
      </div>
      <div v-if="v.why" class="rr-nwhy" :class="v.tn">{{ v.why }}</div>
      <div v-if="v.m === 'report'" class="rr-tr">
        <template v-if="v.trm && v.tr">
          <span class="badge" :class="`b-${v.trm.tone}`">{{ v.trm.label }}</span>
          <span v-if="v.tr.issue != null" class="rr-ti">#{{ v.tr.issue }}</span>
          <span v-if="v.tr.note" class="rr-tn">{{ v.tr.note }}</span>
          <span v-if="v.trw" class="sm mut nw">{{ v.trw }}</span>
        </template>
        <span v-else class="badge b-mute">{{ b.reportTriagePendingLabel?.() ?? "" }}</span>
      </div>
      <template v-if="v.m === 'notify' && v.sd.full">
        <div class="rr-d" :class="{ 'rr-d-clip': v.sd.collapsible && !open }">{{ v.sd.collapsible && !open ? v.sd.preview : v.sd.full }}</div>
        <button v-if="v.sd.collapsible" type="button" class="rr-n rr-d-btn" :class="{ on: open }" :data-rexp="rKey" :aria-expanded="open" @click.stop="onExpand(rKey)">{{ t(open ? "common.notify_det_collapse" : "common.notify_det_expand") }}<span v-html="ico('chev')" /></button>
      </template>
      <div v-else-if="v.det" class="rr-d">{{ v.det }}</div>
      <div v-if="v.kids && open" class="rr-kids">
        <template v-for="kd in kidRows" :key="kd.k">
          <span class="nw">{{ kd.tm }}</span>
          <span class="k" :style="{ color: kd.c }">{{ kd.lbl }}</span>
          <span>{{ kd.msg }}<span v-if="kd.det" class="mut"> · {{ kd.det }}</span></span>
        </template>
      </div>
    </div>
    <span v-if="href" v-html="ico('chevr')" />
  </div>
</template>
