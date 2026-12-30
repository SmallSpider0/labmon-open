<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectResourcesContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  resources: ProjectResourcesContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

function onToggle(ev: Event): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (!el || el.open === props.resources.open) return;
  props.bridge.onToggleDetails("res", el.open);
}
</script>

<template>
  <details
    v-if="resources.folded"
    class="res"
    :open="resources.open"
    @toggle="onToggle"
  >
    <summary v-if="resources.foldEmbed">{{ t("member.page_res_fold_embed") }}</summary>
    <summary v-else>
      <span v-html="t('member.page_res_fold_n', { n: resources.hostCount })" />
      <span v-if="resources.warnHtml" style="display: contents" v-html="resources.warnHtml" />
      {{ t("member.page_res_fold_hint") }}
    </summary>
    <div class="lazy-body">
      <MorphHtml v-if="resources.open && resources.innerHtml" :html="resources.innerHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    </div>
  </details>
  <MorphHtml v-else :html="resources.innerHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
</template>
