<script setup lang="ts">
import type { OpsEmptyStateModel } from "../../bridge/types";

defineProps<{
  model: OpsEmptyStateModel;
}>();
</script>

<template>
  <div class="hosts-empty">
    <div class="he-t">{{ model.title }}</div>
    <p v-if="model.desc" class="sm mut he-d">{{ model.desc }}</p>
    <div v-if="model.actions.length" class="row wrap he-acts">
      <template v-for="act in model.actions" :key="act.key">
        <a
          v-if="act.kind === 'link'"
          :class="act.cls"
          :href="act.href"
          :data-tip="act.tip || undefined"
        >{{ act.label }}</a>
        <button
          v-else
          type="button"
          :class="act.cls"
          :data-drw="act.drw"
          :data-tip="act.tip || undefined"
        >{{ act.label }}</button>
      </template>
    </div>
  </div>
</template>
