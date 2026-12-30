<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectTimelineContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  timeline: ProjectTimelineContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div class="card" style="margin-top: 10px">
    <div class="row" style="flex-wrap: wrap">
      <span class="hd">{{ t("member.page_tl_title") }}</span>
      <span v-if="timeline.helpHtml" style="display: contents" v-html="timeline.helpHtml" />
      <span id="tllegend" class="sm mut" data-own />
      <span class="sp" />
      <span id="tlbar" class="row" style="gap: 6px" data-own />
    </div>
    <div id="tlbox" style="margin-top: 6px" data-own />
    <div id="tlkey" class="tlkey" data-own />
  </div>
</template>
