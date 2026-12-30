<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectGroupsContext, ProjectHostBridge } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  groups: ProjectGroupsContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

function onDoneToggle(ev: Event): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (!el || el.open === props.groups.doneOpen) return;
  props.bridge.onToggleDetails("gdone", el.open);
}
</script>

<template>
  <div class="card" data-mk="groups" :style="{ '--gcnt-w': groups.cntWidth }">
    <div class="row">
      <span class="hd">{{ t("member.page_grp_title") }}</span>
      <span v-if="groups.helpHtml" style="display: contents" v-html="groups.helpHtml" />
      <span class="sp" />
      <span class="sm mut">{{ t("member.page_grp_hdr") }}</span>
    </div>

    <div
      v-for="g in groups.activeRows"
      :key="g.id"
      class="grow"
      :class="{ on: g.active }"
      :data-gid="g.id"
      role="button"
      tabindex="0"
      :aria-pressed="g.active"
      :data-tip="g.tip"
    >
      <span class="row" style="gap: 6px">
        <span class="dot" :style="{ background: g.color }" />
        <span class="ell">{{ g.label }}</span>
      </span>
      <span style="display: contents" v-html="g.barHtml" />
      <span class="mono num nw" style="text-align: right">{{ g.countText }}</span>
      <span class="nw" style="text-align: right" v-html="g.statusHtml" />
    </div>

    <details
      v-if="groups.doneCount > 0"
      class="gdone"
      data-mk="gdone"
      :open="groups.doneOpen"
      @toggle="onDoneToggle"
    >
      <summary class="sm mut" style="cursor: pointer; padding: 4px 0" :data-tip="groups.doneTip">
        {{ t("member.page_grp_done_sum", { n: groups.doneCount, jobs: groups.doneJobs }) }}{{ groups.doneMany ? "" : t("member.page_grp_done_old") }}
        <span class="sqs">
          <span v-if="groups.doneCut > 0" class="mut" :data-tip="groups.doneCutTip">…</span>
          <span
            v-for="sq in groups.doneSquares"
            :key="sq.id"
            class="gsq"
            :data-gsq="sq.id"
            :style="{ background: sq.color }"
            :data-tip="sq.tip"
          />
        </span>
      </summary>
      <div class="gdl">
        <template v-if="groups.doneOpen">
          <div
            v-for="g in groups.doneRows"
            :key="g.id"
            class="grow"
            :class="{ on: g.active }"
            :data-gid="g.id"
            role="button"
            tabindex="0"
            :aria-pressed="g.active"
            :data-tip="g.tip"
          >
            <span class="row" style="gap: 6px">
              <span class="dot" :style="{ background: g.color }" />
              <span class="ell">{{ g.label }}</span>
            </span>
            <span style="display: contents" v-html="g.barHtml" />
            <span class="mono num nw" style="text-align: right">{{ g.countText }}</span>
            <span class="nw" style="text-align: right" v-html="g.statusHtml" />
          </div>
        </template>
      </div>
    </details>

    <div v-if="groups.calHtml" class="sm mut" style="margin-top: 4px" :data-tip="groups.calTip">
      {{ t("member.page_grp_cal_lbl") }}<span v-html="groups.calHtml" />
    </div>
  </div>
</template>
