<script setup lang="ts">
import { onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewHostContext, OverviewModId } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import OverviewAlerts from "./OverviewAlerts.vue";
import OverviewKpis from "./OverviewKpis.vue";
import OverviewSvcCard from "./OverviewSvcCard.vue";
import OverviewTasksSlot from "./OverviewTasksSlot.vue";

const props = defineProps<{
  lang: Language;
  context: OverviewHostContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const hasModContent = (id: OverviewModId): boolean => {
  const c = props.context;
  if (id === "kpi") return c.kpis.cards.length > 0;
  if (id === "projects") return !!c.projectsHtml;
  if (id === "tasks") return c.tasks.visible;
  if (id === "hosts") return !!c.hostsHtml;
  if (id === "svc") return c.svc !== null;
  return !!c.recHtml;
};

onMounted(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.drawTimeline();
});
onUpdated(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.drawTimeline();
  props.bridge.onFlush?.();
});
</script>

<template>
  <template v-if="context.emptyOnboardOnly">
    <OverviewAlerts :lang="lang" :alerts="context.alerts" :bridge="bridge" />
    <MorphHtml v-if="context.introHtml" :html="context.introHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
  </template>
  <template v-else>
    <MorphHtml v-if="context.introHtml" :html="context.introHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <MorphHtml v-if="context.checklistHtml" :html="context.checklistHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <template v-if="!context.alertsAfterKpi">
      <OverviewAlerts :lang="lang" :alerts="context.alerts" :bridge="bridge" />
      <MorphHtml v-if="context.personalHintHtml" :html="context.personalHintHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    </template>

    <template v-for="modId in context.activeOrder" :key="modId">
      <section v-if="hasModContent(modId)" :id="'hmod-' + modId" class="home-mod" :data-hmod="modId">
        <OverviewKpis v-if="modId === 'kpi'" :lang="lang" :kpis="context.kpis" :bridge="bridge" />
        <MorphHtml v-else-if="modId === 'projects'" cls="hm-bridge" :html="context.projectsHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
        <OverviewTasksSlot v-else-if="modId === 'tasks'" :lang="lang" :tasks="context.tasks" :bridge="bridge" />
        <MorphHtml v-else-if="modId === 'hosts'" cls="hm-bridge" :html="context.hostsHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
        <OverviewSvcCard v-else-if="modId === 'svc' && context.svc" :lang="lang" :svc="context.svc" :bridge="bridge" />
        <MorphHtml v-else-if="modId === 'rec'" cls="hm-bridge" :html="context.recHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      </section>
      <template v-if="modId === 'kpi' && context.alertsAfterKpi">
        <OverviewAlerts :lang="lang" :alerts="context.alerts" :bridge="bridge" />
        <MorphHtml v-if="context.personalHintHtml" :html="context.personalHintHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      </template>
    </template>

    <div v-if="context.allHidden" class="card home-all-hidden">
      <div class="empty">
        {{ t("member.home_all_hidden") }}
        <div class="row wrap" style="justify-content: center; gap: 8px; margin-top: 8px">
          <button
            type="button"
            class="btn pri mini-btn"
            :data-drw="context.customHref"
          >{{ t("member.home_custom_btn") }}</button>
          <button
            type="button"
            class="btn mini-btn"
            data-hact="reset-prefs"
            @click.stop="bridge.runHomeAction('reset-prefs')"
          >{{ t("member.home_reset_prefs") }}</button>
        </div>
      </div>
    </div>
  </template>
</template>
