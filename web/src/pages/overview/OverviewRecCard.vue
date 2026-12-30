<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewRecContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  rec: OverviewRecContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const chevSvg = computed(() => props.bridge.iconSvg?.("chev") ?? "");
</script>

<template>
  <details class="card fold" :data-fold="'rec:' + rec.key" :open="rec.open">
    <summary class="chd" style="flex-wrap: wrap">
      <span style="display: contents" v-html="chevSvg" />
      <b>{{ t("member.home_rec_card_title") }}</b>
      <span
        v-for="tab in rec.tabs"
        :key="tab.id"
        class="rtab"
        :class="{ on: rec.open && tab.id === rec.activeId }"
        :data-rtab="tab.id"
        :data-rkey="rec.key"
        role="button"
      >{{ tab.name }}<span class="mut" v-html="tab.noteHtml" /></span>
    </summary>
    <MorphHtml v-if="rec.open" :html="rec.bodyHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
  </details>
</template>
