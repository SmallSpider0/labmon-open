<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectJobsContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  jobs: ProjectJobsContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

function onToggle(ev: Event): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (!el || el.open === props.jobs.open) return;
  props.bridge.onToggleDetails("jobs", el.open);
}
</script>

<template>
  <details
    class="jobs"
    :open="jobs.open"
    @toggle="onToggle"
  >
    <summary>{{ t("member.page_jdet_sum", { n: jobs.total }) }}</summary>
    <div class="lazy-body">
      <MorphHtml v-if="jobs.open && jobs.innerHtml" :html="jobs.innerHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    </div>
  </details>
</template>
