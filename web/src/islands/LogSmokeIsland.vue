<script setup lang="ts">
import { computed, toRef } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type { TranslateFn } from "../bridge/types";
import { useI18n } from "../bridge/useI18n";

const props = defineProps<{
  lang: Language;
  translate: TranslateFn;
  title?: string;
  count?: number;
}>();

const { lang, t } = useI18n(props.translate, toRef(props, "lang"));

const heading = computed(() => props.title || t("common.nav_log"));
const badgeText = computed(() => (props.count !== undefined ? String(props.count) : ""));
</script>

<template>
  <section class="card v2-smoke" data-v2-island="log-smoke" :data-lang="lang">
    <div class="chd">
      <b>{{ heading }}</b>
      <span v-if="badgeText" class="badge b-mute">{{ badgeText }}</span>
    </div>
    <p class="sm mut">{{ lang }}</p>
  </section>
</template>
