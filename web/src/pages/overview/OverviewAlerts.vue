<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewAlertsContext, OverviewHomeBridge } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  alerts: OverviewAlertsContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const flagSvg = computed(() => props.bridge.iconSvg?.("flag") ?? "");

const escText = (s: string): string => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

const reportTextHtml = computed(() =>
  props.alerts.reportPending > 0
    ? t("member.home_rpt_pending", { n: `<b>${props.alerts.reportPending}</b>` })
    : "",
);

const svcHiddenHtml = computed(() => {
  const sh = props.alerts.svcHidden;
  if (!sh) return "";
  return t("member.home_svc_alert_bar", {
    title: `<b>${escText(sh.title)}</b>`,
    parts: sh.parts,
  });
});

const itemCls = (hasAct: boolean, tier: "top" | "dsk" | "more"): string =>
  ["al-it", hasAct ? "al-has-act" : "", tier === "dsk" ? "al-dsk" : tier === "more" ? "al-more" : ""]
    .filter(Boolean)
    .join(" ");

const onReportClick = (ev: MouseEvent) => {
  if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
  ev.preventDefault();
  props.bridge.nav(props.alerts.reportHref);
};
</script>

<template>
  <div v-if="alerts.na > 0" id="home-alerts" class="alerts" :class="{ 'al-open': alerts.expanded }">
    <MorphHtml
      v-for="(item, idx) in alerts.items"
      :key="idx"
      :cls="itemCls(item.hasAct, item.tier)"
      :html="item.html"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <div v-if="alerts.toggleMode" class="al-tgl" :class="{ 'mob-only': alerts.toggleMode === 'mob' }">
      <button
        type="button"
        class="lnk sm"
        data-alexp
        :aria-expanded="alerts.expanded"
        @click.stop="bridge.toggleAlerts()"
      >
        <template v-if="alerts.expanded">{{ t("member.home_al_collapse") }}</template>
        <template v-else-if="alerts.toggleMode === 'all'">
          <span class="dsk">{{ t("member.home_al_expand", { n: alerts.toggleMoreN }) }}</span>
          <span class="mob">{{ t("member.home_al_expand", { n: alerts.toggleMobN }) }}</span>
        </template>
        <template v-else>{{ t("member.home_al_expand", { n: alerts.toggleMobN }) }}</template>
      </button>
    </div>
  </div>
  <div v-if="alerts.ackErr" class="rn-err al-ack-err" role="alert">{{ alerts.ackErr }}</div>
  <MorphHtml
    v-if="alerts.platformFaultHtml"
    :html="alerts.platformFaultHtml"
    :morph="bridge.morphHtml"
    :on-applied="bridge.onFlush"
  />
  <div v-if="alerts.reportPending > 0" id="home-report-notice" class="home-rpt-note" role="status">
    <span style="display: contents" v-html="flagSvg" />
    <span class="hrn-txt" v-html="reportTextHtml" />
    <a class="hrn-go" :href="alerts.reportHref" @click="onReportClick">{{ t("member.home_rpt_go") }}</a>
  </div>
  <div v-if="alerts.svcHidden" id="home-svc-alert" class="alerts svc-hidden-bar" role="alert">
    <div class="al-it svc-hb-row">
      <span class="svc-hb-msg" v-html="svcHiddenHtml" />
      <button
        type="button"
        class="btn mini-btn"
        data-hact="svc-show"
        @click.stop="bridge.runHomeAction('svc-show')"
      >{{ t("member.home_svc_show_btn") }}</button>
    </div>
  </div>
</template>
