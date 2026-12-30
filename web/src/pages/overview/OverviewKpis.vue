<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewKpisContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  kpis: OverviewKpisContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div class="kpis" :class="kpis.colsCls">
    <div
      v-for="card in kpis.cards"
      :key="card.id"
      class="kpi kpi-go"
      :class="{ on: card.active }"
      tabindex="0"
      role="button"
      :data-drw="card.href"
      :data-hkpi="card.id"
      aria-haspopup="dialog"
      :aria-expanded="card.active ? 'true' : 'false'"
      :data-tip="card.tip || undefined"
    >
      <div class="k">
        <span class="kt">{{ card.title }}</span>
        <span class="kh">{{ t("member.home_kpi_details_lbl") }}</span>
      </div>
      <div class="v" :style="card.valStyle || undefined" v-html="card.valHtml" />
      <div class="s" v-html="card.subHtml" />
    </div>
  </div>
</template>
