<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import type { Language, ReportStatus, ReportTriage, ReportsSummary } from "../../../../labmon/types/api.generated";
import type { RecordsApiClient } from "../../api/client";
import type { OverviewHostBridge } from "../../bridge/types";

const props = defineProps<{
  reportId: string;
  current: ReportTriage | undefined;
  open: boolean;
  lang: Language;
  bridge: OverviewHostBridge;
  client: RecordsApiClient;
  onToggle: (rid: string) => void;
  onSaved: (payload: { rid: string; triage: ReportTriage; summary: ReportsSummary }) => void;
}>();

const rootRef = ref<HTMLElement | null>(null);
const draftStatus = ref<ReportStatus>("accepted");
const draftIssue = ref("");
const draftNote = ref("");
const busy = ref(false);
const errMsg = ref("");

const rt = (k: string, p?: Readonly<Record<string, unknown>>) => props.bridge.t(`admin.sched_rt_${k}`, p);
const statusEntries = computed(() => { void props.lang; return props.bridge.reportTriageEntries?.() ?? []; });

function onDocClick(ev: Event): void {
  if (props.open && !busy.value && !rootRef.value?.contains(ev.target as Node | null)) props.onToggle("");
}

function onDocKey(ev: KeyboardEvent): void {
  if (!props.open || ev.key !== "Escape") return;
  ev.preventDefault();
  ev.stopPropagation();
  if (!busy.value) props.onToggle("");
}

const bindDoc = (on: boolean) => {
  const fn = on ? document.addEventListener : document.removeEventListener;
  fn.call(document, "pointerdown", onDocClick, true);
  fn.call(document, "keydown", onDocKey as EventListener, true);
};

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      draftStatus.value = props.current?.status ?? "accepted";
      draftIssue.value = props.current?.issue != null ? String(props.current.issue) : "";
      draftNote.value = props.current?.note ?? "";
      errMsg.value = "";
      nextTick(() => props.bridge.fitPops?.());
    }
    bindDoc(isOpen);
  },
  { immediate: true },
);

watch(errMsg, () => {
  if (props.open) nextTick(() => props.bridge.fitPops?.());
});

onBeforeUnmount(() => bindDoc(false));

async function onSave(): Promise<void> {
  if (busy.value) return;
  const rawIssue = draftIssue.value.trim();
  let issue: number | null = null;
  if (rawIssue) {
    if (!/^[1-9]\d*$/.test(rawIssue) || Number(rawIssue) > 1e7) {
      errMsg.value = rt("err_issue");
      return;
    }
    issue = Number(rawIssue);
  }
  const note = draftNote.value.trim();
  if (note.length > 200) {
    errMsg.value = rt("err_note");
    return;
  }
  busy.value = true;
  errMsg.value = "";
  const res = await props.client.postReportTriage({ report_id: props.reportId, status: draftStatus.value, issue, note });
  busy.value = false;
  if (!res.ok) { errMsg.value = res.error; return; }
  if (res.status !== 200) { errMsg.value = `HTTP ${res.status}`; return; }
  props.onSaved({ rid: props.reportId, triage: res.data.triage, summary: res.data.reports_summary });
  props.onToggle("");
}
</script>

<template>
  <span ref="rootRef" class="popw" @click="(e) => e.stopPropagation()">
    <button type="button" class="btn mini-btn" data-rtriage="open" :data-rid="reportId" @click="onToggle(reportId)">
      {{ rt(current ? "edit" : "open") }}
    </button>
    <div v-if="open" class="pop pop-c" role="dialog" :aria-label="rt('title', { rid: reportId })">
      <div class="rt-form">
        <b>{{ rt("title", { rid: reportId }) }}</b>
        <div class="rt-fld">
          <span class="rt-lbl">{{ bridge.t("member.page_jdet_th_st") }}</span>
          <div class="wqs rt-opts" role="radiogroup" :aria-label="rt('status_aria')">
            <button
              v-for="[stKey, stLabel] in statusEntries"
              :key="stKey"
              type="button"
              class="wq"
              :class="{ on: draftStatus === stKey }"
              role="radio"
              :aria-checked="draftStatus === stKey"
              :data-rtst="stKey"
              @click="draftStatus = stKey as ReportStatus"
            >
              {{ stLabel }}
            </button>
          </div>
        </div>
        <span class="sm mut">{{ rt("auto_note", { fixed: bridge.reportTriageLabel?.("fixed") ?? "fixed", deployed: bridge.reportTriageLabel?.("deployed") ?? "deployed" }) }}</span>
        <label>
          {{ rt("issue_lbl") }}
          <input
            type="number"
            min="1"
            step="1"
            inputmode="numeric"
            data-pop-field="issue"
            :value="draftIssue"
            :placeholder="rt('issue_ph')"
            @input="draftIssue = ($event.target as HTMLInputElement).value"
          />
        </label>
        <label>
          {{ rt("note_lbl") }}
          <input
            type="text"
            maxlength="200"
            data-pop-field="note"
            :value="draftNote"
            :placeholder="rt('note_ph')"
            @input="draftNote = ($event.target as HTMLInputElement).value"
          />
        </label>
        <div v-if="errMsg" class="rn-err">{{ errMsg }}</div>
      </div>
      <div class="pop-b">
        <button type="button" class="btn" :disabled="busy" @click="onToggle('')">{{ bridge.t("common.cancel") }}</button>
        <button type="button" class="btn pri" data-rtriage="save" :data-rid="reportId" :disabled="busy" @click="onSave">{{ bridge.t(busy ? "common.saving" : "common.save") }}</button>
      </div>
    </div>
  </span>
</template>
