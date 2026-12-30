<script setup lang="ts">
import type { OpsPoolUserSummaryModel } from "../../bridge/types";

defineProps<{
  model: OpsPoolUserSummaryModel;
}>();
</script>

<template>
  <div class="pool-my-grid" :aria-label="model.ariaLabel">
    <div v-for="card in model.cards" :key="card.key" class="pmy-card">
      <div class="pmy-k">
        <span :data-tip="card.labelTip || undefined">{{ card.label }}</span>
        <span v-if="card.labelBadgesHtml" v-html="card.labelBadgesHtml" />
      </div>
      <div class="pmy-v" :class="{ num: card.numValue }">
        {{ card.valueText }}
        <span v-if="card.valueBadgesHtml" v-html="card.valueBadgesHtml" />
      </div>
      <div
        class="pmy-s"
        :class="{ num: card.numSub }"
        :data-tip="card.subTip || undefined"
      >{{ card.subText }}</div>
    </div>
  </div>
</template>
