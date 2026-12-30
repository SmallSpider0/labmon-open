<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewTasksContext, OverviewTlCtlContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import OverviewTimelineCtl from "./OverviewTimelineCtl.vue";

const props = defineProps<{
  lang: Language;
  tasks: OverviewTasksContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const showTl = computed(() => props.tasks.hasTl && props.tasks.tlOpen);
const liveTlCtl = ref<OverviewTlCtlContext | null>(props.tasks.tlCtl);

watch(
  () => props.tasks.tlCtl,
  (next) => {
    if (next && (!liveTlCtl.value || liveTlCtl.value.sig !== next.sig)) {
      liveTlCtl.value = next;
    } else if (!next) {
      liveTlCtl.value = null;
    }
  },
);

const onTlCtlUpdate = (next: OverviewTlCtlContext) => {
  if (liveTlCtl.value?.sig === next.sig) return;
  liveTlCtl.value = next;
};

const EMPTY_CTL: OverviewTlCtlContext = {
  sig: "",
  showHost: true,
  showPoolFilter: false,
  poolGroups: [],
  pool: "",
  hasFarPlan: false,
  tlFar: "agg",
  canHideIdle: false,
  hideIdle: false,
  idleCount: 0,
  hiddenIdle: 0,
  occHintHtml: "",
};

onMounted(() => {
  props.bridge.registerTlCtl?.(onTlCtlUpdate);
});
onBeforeUnmount(() => {
  props.bridge.registerTlCtl?.(null);
});
</script>

<template>
  <div v-if="tasks.visible" class="card">
    <div class="chd wrap">
      <b>{{ tasks.title }}</b>
      <span v-if="tasks.helpHtml" style="display: contents" v-html="tasks.helpHtml" />
      <MorphHtml tag="span" cls="sm mut" :html="tasks.headHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <span v-if="showTl" id="tlbar" data-own="1" />
      <span v-else class="sp" />
      <MorphHtml v-if="tasks.dispMenuHtml" :html="tasks.dispMenuHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    </div>
    <template v-if="showTl">
      <OverviewTimelineCtl :lang="lang" :ctl="liveTlCtl || EMPTY_CTL" :bridge="bridge" />
      <div id="tlstuck" class="tl-stuck sm" data-own="1" />
      <div id="tlhorizon" class="tl-stuck is-horizon sm" data-own="1" />
      <div id="tlmeta" class="tl-meta sm" data-own="1" />
      <div id="tllegend" class="sm" data-own="1" />
      <div id="tlbox" data-own="1" />
      <div id="tlkey" class="tlkey" :class="{ open: tasks.tlKeyOpen }" data-own="1" />
    </template>
    <MorphHtml v-if="tasks.listOpen && tasks.listHtml" :html="tasks.listHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <div v-else-if="tasks.showNoTlEmpty" class="empty">{{ t("member.home_tk_no_tl") }}</div>
  </div>
</template>
