<script setup lang="ts">
import type { OpsSummaryItem } from "../../bridge/types";

defineProps<{
  items: ReadonlyArray<OpsSummaryItem>;
  cls?: string;
}>();
</script>

<template>
  <div v-if="items.length" :class="['fsum', 'usum', cls].filter(Boolean).join(' ')">
    <span
      v-for="item in items"
      :key="item.key"
      class="fs"
      :class="{ bad: item.tone === 'bad', warn: item.tone === 'warn' }"
      :data-tip="item.tip || undefined"
    >
      <span class="mut">{{ item.label }}</span>
      <b
        v-if="item.valueHtml"
        :style="item.tone === 'bad' ? 'color:var(--bad)' : item.tone === 'warn' ? 'color:var(--warn)' : undefined"
        v-html="item.valueHtml"
      />
      <b
        v-else
        :style="item.tone === 'bad' ? 'color:var(--bad)' : item.tone === 'warn' ? 'color:var(--warn)' : undefined"
      >{{ item.valueText }}</b>
    </span>
  </div>
</template>
