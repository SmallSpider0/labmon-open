<script setup lang="ts">
import type { OpsSwitcherModel } from "../../bridge/types";

defineProps<{
  model: OpsSwitcherModel;
}>();
</script>

<template>
  <div v-if="model.items.length >= 2" class="ent-sw-bar sm num">
    <div v-if="model.headHtml" class="ent-sw-head" v-html="model.headHtml" />
    <nav class="ent-sw-list" :aria-label="model.ariaLabel">
      <a
        v-for="item in model.items"
        :key="item.id"
        class="ent-sw-item"
        :class="{ on: item.active }"
        :href="item.href"
        data-ent-sw="1"
        :data-ent-id="item.id"
        :aria-current="item.active ? 'page' : undefined"
        :data-tip="item.tip || undefined"
      >
        <span :class="`ent-sw-dot ent-sw-dot-${item.dot}`" aria-hidden="true" />
        <span class="ent-sw-nm">{{ item.label }}</span>
        <template v-if="item.meta">
          <span class="ent-sw-sep" aria-hidden="true">·</span>
          <span class="ent-sw-meta">{{ item.meta }}</span>
        </template>
      </a>
    </nav>
  </div>
</template>
