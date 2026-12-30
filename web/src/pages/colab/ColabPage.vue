<script setup lang="ts">
import { onMounted, onUpdated, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { ColabHostBridge, ColabHostContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import ColabPoolCard from "./ColabPoolCard.vue";
import ColabSwitcher from "./ColabSwitcher.vue";

const props = defineProps<{
  lang: Language;
  context: ColabHostContext;
  bridge: ColabHostBridge;
}>();

onMounted(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.syncColabSwitcherScroll?.();
});
onUpdated(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.onFlush?.();
});
watch(
  () => props.context.activePoolId,
  () => {
    props.bridge.syncColabSwitcherScroll?.();
  },
);
</script>

<template>
  <div v-if="context.msgText" class="rn-state" style="margin-bottom: 12px">{{ context.msgText }}</div>
  <MorphHtml
    v-if="context.invHtml"
    :html="context.invHtml"
    :morph="bridge.morphHtml"
    :on-applied="bridge.onFlush"
  />
  <MorphHtml
    v-if="context.oauthAdminHtml"
    :html="context.oauthAdminHtml"
    :morph="bridge.morphHtml"
    :on-applied="bridge.onFlush"
  />
  <MorphHtml
    v-if="context.emptyHtml"
    :html="context.emptyHtml"
    :morph="bridge.morphHtml"
    :on-applied="bridge.onFlush"
  />
  <template v-else-if="context.card">
    <MorphHtml
      v-if="context.pushBannerHtml"
      :html="context.pushBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <ColabSwitcher
      v-if="context.switcher"
      :model="context.switcher"
      :on-nav="bridge.nav"
    />
    <ColabPoolCard
      :lang="lang"
      :card="context.card"
      :bridge="bridge"
    />
    <MorphHtml
      v-if="context.sharedGhostHtml"
      :html="context.sharedGhostHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
  </template>
</template>
