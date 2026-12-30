<script setup lang="ts">
import { onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectHostContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import ProjectGroupsCard from "./ProjectGroupsCard.vue";
import ProjectJobsSlot from "./ProjectJobsSlot.vue";
import ProjectKpis from "./ProjectKpis.vue";
import ProjectResourcesSlot from "./ProjectResourcesSlot.vue";
import ProjectRunningCard from "./ProjectRunningCard.vue";
import ProjectTimelineCard from "./ProjectTimelineCard.vue";
import ProjectTopline from "./ProjectTopline.vue";

const props = defineProps<{
  lang: Language;
  context: ProjectHostContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

onMounted(() => {
  props.bridge.drawTimeline();
  props.bridge.onFlush();
});
onUpdated(() => {
  props.bridge.drawTimeline();
  props.bridge.onFlush();
});
</script>

<template>
  <div v-if="context.mode === 'loading'" class="card pg-loading">
    <div class="pg-loading-hd" role="status" aria-live="polite">
      <b v-if="context.switchTitle" class="ell">{{ context.switchTitle }}</b>
      <span>{{ context.switchMsg || t("member.page_switch_loading") }}</span>
    </div>
    <div class="pg-loading-bars" aria-hidden="true"><span /><span /><span /></div>
  </div>
  <div v-else-if="context.mode === 'error'" class="card pg-loading">
    <div class="pg-loading-hd" role="alert">
      <span class="jdet-err">{{ t("member.page_switch_err", { msg: context.switchErr }) }}</span>
      <button type="button" class="btn" data-switch-retry>{{ t("member.page_retry") }}</button>
    </div>
  </div>
  <div v-else-if="context.mode === 'empty'">{{ t("member.page_no_data") }}</div>
  <template v-else>
    <MorphHtml v-if="context.annHtml" :html="context.annHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <ProjectTopline v-if="context.topline" :lang="lang" :top="context.topline" :bridge="bridge" />
    <MorphHtml v-if="context.pushHtml" :html="context.pushHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <ProjectKpis v-if="context.kpis" :lang="lang" :kpis="context.kpis" :bridge="bridge" />
    <ProjectTimelineCard v-if="context.timeline" :lang="lang" :timeline="context.timeline" :bridge="bridge" />
    <div v-if="context.groups || context.running" class="cols" :class="{ stack: context.colsStack }">
      <ProjectGroupsCard v-if="context.groups" :lang="lang" :groups="context.groups" :bridge="bridge" />
      <ProjectRunningCard v-if="context.running" :lang="lang" :running="context.running" :bridge="bridge" />
    </div>
    <ProjectResourcesSlot v-if="context.resources" :lang="lang" :resources="context.resources" :bridge="bridge" />
    <ProjectJobsSlot v-if="context.jobs" :lang="lang" :jobs="context.jobs" :bridge="bridge" />
    <p v-if="context.footText" class="sm mut" style="margin-top: 14px">{{ context.footText }}</p>
  </template>
</template>
