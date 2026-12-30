<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewOnboardContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  onboard: OverviewOnboardContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <section class="card">
    <div class="chd wrap">
      <b>{{ onboard.title }}</b>
      <span class="badge" :class="onboard.doneN === 4 ? 'b-ok' : 'b-mute'">{{ t("member.home_ob_progress", { done: onboard.doneN }) }}</span>
    </div>
    <div class="ob-list">
      <div
        v-for="step in onboard.steps"
        :key="step.n"
        class="ob-step"
        :class="{ done: step.ok, locked: step.locked }"
      >
        <span class="ob-mark" aria-hidden="true">{{ step.ok ? "\u2713" : step.n }}</span>
        <div class="ob-body">
          <div class="ob-title">
            <b>{{ step.title }}</b>
            <span class="badge" :class="step.ok ? 'b-ok' : 'b-mute'">{{ t(step.ok ? "member.home_ob_done" : "member.home_ob_pending") }}</span>
          </div>
          <div class="ob-desc sm" v-html="step.descHtml" />
        </div>
        <div v-if="step.actsHtml" class="ob-acts row wrap" v-html="step.actsHtml" />
      </div>
    </div>
    <p v-if="onboard.neverText" class="sm mut ob-never">{{ onboard.neverText }}</p>
  </section>
</template>
