<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectToplineContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import ProjectEscalations from "./ProjectEscalations.vue";

const props = defineProps<{
  lang: Language;
  top: ProjectToplineContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div>
    <div class="top">
      <template v-if="top.embed">
        <span class="sm" v-html="top.hostsHtml" />
        <span v-if="top.badgesHtml" style="display: contents" v-html="top.badgesHtml" />
        <span v-if="top.alertCount > 0" class="sm" style="color: var(--bad); font-weight: 600">⚠ {{ t("member.page_alerts_n", { n: top.alertCount }) }}</span>
        <span v-else class="sm" style="color: var(--ok)">✓ {{ t("member.page_alerts_ok") }}</span>
      </template>
      <template v-else>
        <div class="project-title">
          <a v-if="top.live" class="sm" href="../../" style="color: var(--accent); text-decoration: none">{{ t("member.page_back_overview") }}</a>
          <span v-if="top.colorDotHtml" style="display: contents" v-html="top.colorDotHtml" />
          <h1 :data-tip="top.title">{{ top.title }}</h1>
          <span v-if="top.roBadgeText" class="badge b-mute proj-other-tag" data-proj-ro="1">{{ top.roBadgeText }}</span>
        </div>
        <div class="project-actions">
          <span v-if="top.themeBtnHtml" style="display: contents" v-html="top.themeBtnHtml" />
          <button v-if="top.canCollect" class="btn" data-now :disabled="top.busy">{{ t("member.page_collect_now") }}</button>
          <a v-if="top.canMaint" class="btn" :href="top.maintHref" style="text-decoration: none" data-maint-entry="1">{{ t("common.feat_maintenance_retry_label") }}</a>
          <a v-if="top.canManage" class="btn" :href="top.manageHref" style="text-decoration: none" :data-tip="t('member.page_manage_tip')">{{ t("member.page_manage") }}</a>
        </div>
        <div class="project-meta">
          <span class="mut sm" :style="top.stale ? 'color: var(--bad); font-weight: 600' : undefined">{{ top.updatedText }}</span>
          <span class="sm" v-html="top.hostsHtml" />
          <span v-if="top.badgesHtml" style="display: contents" v-html="top.badgesHtml" />
          <span v-if="top.alertCount > 0" class="sm" style="color: var(--bad); font-weight: 600">⚠ {{ t("member.page_alerts_n", { n: top.alertCount }) }}</span>
          <span v-else class="sm" style="color: var(--ok)">✓ {{ t("member.page_alerts_ok") }}</span>
        </div>
        <div class="project-feedback" role="status" v-html="top.feedbackHtml" />
      </template>
    </div>
    <MorphHtml v-if="top.alertsHtml" :html="top.alertsHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <div v-if="top.ackErr" class="rn-err al-ack-err" role="alert">{{ top.ackErr }}</div>
    <ProjectEscalations :lang="lang" :esc="top.escalations" :bridge="bridge" />
    <MorphHtml v-if="top.platformFaultHtml" :html="top.platformFaultHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
  </div>
</template>
