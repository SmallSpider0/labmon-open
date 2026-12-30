<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type {
  ProjectHostBridge,
  ProjectRunCompactGroup,
  ProjectRunningContext,
} from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  running: ProjectRunningContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

function onGroupToggle(ev: Event, grp: ProjectRunCompactGroup): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (!el || el.open === grp.open) return;
  props.bridge.onToggleDetails("rgrp", el.open, grp.key);
}
</script>

<template>
  <div class="card" data-mk="running">
    <div class="row">
      <span class="hd">{{ t("member.page_st_running") }}</span>
      <span v-if="running.helpHtml" style="display: contents" v-html="running.helpHtml" />
      <span v-if="running.many" class="sm mut">{{ t("member.page_n_items", { n: running.runCount }) }}</span>
      <span class="sp" />
      <div v-if="running.many" class="seg">
        <button type="button" data-rv="compact" :class="{ on: running.compact }">{{ t("member.page_run_compact") }}</button>
        <button type="button" data-rv="full" :class="{ on: !running.compact }">{{ t("member.page_run_full") }}</button>
      </div>
      <span v-else class="sm mut">{{ t("member.page_run_hdr") }}</span>
    </div>

    <span v-if="running.compact && running.compactHintsHtml" style="display: contents" v-html="running.compactHintsHtml" />

    <template v-if="running.compact">
      <details
        v-for="grp in running.groups"
        :key="grp.key"
        class="rgrp"
        :data-rg="grp.key"
        :data-mk="'rg:' + grp.key"
        :open="grp.open"
        @toggle="onGroupToggle($event, grp)"
      >
        <summary :data-tip="grp.tip">
          <span class="dot" :style="{ background: grp.color }" />
          <b class="ell">{{ grp.label }}</b>
          <span class="sm mut nw">{{ grp.metaText }}</span>
        </summary>
        <div class="rjobs">
          <div v-for="row in grp.rows" :key="row.id" class="jr" :data-tip="row.tip">
            <span class="mono ell">
              {{ row.name }}<template v-if="row.mgTag"> <span class="sm mut num">[{{ row.mgTag }}]</span></template><template v-if="row.unbalLabel"> <span class="badge b-warn tag-sm">{{ row.unbalLabel }}</span></template>
            </span>
            <span class="sm mut ell hide-sm">{{ row.lane }}</span>
            <span style="display: contents" v-html="row.barHtml" />
            <span class="sm num ell" style="text-align: right" v-html="row.rightHtml" />
            <span v-if="row.ltBtnHtml" style="display: contents" v-html="row.ltBtnHtml" />
          </div>
        </div>
      </details>
      <div
        v-if="running.idleText"
        class="sm"
        :style="{ marginTop: '6px', color: running.idleBad ? 'var(--bad)' : 'var(--muted)' }"
        :data-tip="running.idleTip"
      >{{ running.idleText }}</div>
    </template>
    <MorphHtml v-else-if="running.fullHtml" cls="rfull" :html="running.fullHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <div v-else class="sm mut">{{ t("member.page_run_empty") }}</div>
  </div>
</template>
