<script setup lang="ts">
import { onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { HostDetailContext, OpsHostBridge } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  context: HostDetailContext;
  bridge: OpsHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

onMounted(() => props.bridge.syncTopHeight?.());
onUpdated(() => { props.bridge.syncTopHeight?.(); props.bridge.onFlush?.(); });
</script>

<template>
  <div v-if="context.state === 'missing'" class="card empty">
    <template v-if="context.missing">{{ context.missing.before }}<a v-if="context.missing.href" :href="context.missing.href">{{ context.missing.linkText }}</a>{{ context.missing.after }}</template>
    <template v-else>{{ t("disk.host_not_found") }}</template>
  </div>
  <MorphHtml
    v-else-if="context.state === 'ended'"
    :html="context.endedHtml"
    :morph="bridge.morphHtml"
    :on-applied="bridge.onFlush"
  />
  <template v-else>
    <div v-if="context.roTone" class="lanbar ro-notice" data-host-ro="1">
      <b>{{ t(context.roTone === "personal" ? "common.hst_other_ro_banner" : "common.hst_other_ro_tag") }}</b>
    </div>
    <MorphHtml
      v-if="context.alertHtml"
      :html="context.alertHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="context.hostCardHtml"
      :html="context.hostCardHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="context.renewHtml"
      :html="context.renewHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <template v-if="context.waitText">
      <div class="card empty">{{ context.waitText }}</div>
    </template>
    <template v-else>
      <MorphHtml
        v-if="context.adoptHtml"
        :html="context.adoptHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        v-if="context.resHtml"
        :html="context.resHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        v-if="context.tasksHtml"
        :html="context.tasksHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
    </template>
    <MorphHtml
      v-if="context.recHtml"
      :html="context.recHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
  </template>
</template>
