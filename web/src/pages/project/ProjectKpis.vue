<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectKpisContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  kpis: ProjectKpisContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div class="kpis">
    <div
      v-for="card in kpis.cards"
      :key="card.id"
      class="kpi"
      :class="{ on: card.open }"
      :data-kpi="card.id"
      :data-mk="card.id"
      role="button"
      tabindex="0"
      aria-haspopup="dialog"
      :aria-expanded="card.open"
      :data-tip="card.tip"
    >
      <div class="k">
        <span class="kt" v-html="card.titleHtml" />
        <span class="kh">{{ t("member.page_kpi_detail") }}</span>
      </div>
      <div class="v" :style="card.valStyle || undefined" v-html="card.valHtml" />
      <span v-if="card.midHtml" style="display: contents" v-html="card.midHtml" />
      <div v-if="card.subHtml" class="s" v-html="card.subHtml" />
    </div>
  </div>
</template>
