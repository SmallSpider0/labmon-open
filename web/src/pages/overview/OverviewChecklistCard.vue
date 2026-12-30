<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewChecklistContext, OverviewHomeBridge } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  checklist: OverviewChecklistContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <section
    class="card ob-ck"
    :class="{ 'all-push': checklist.pushOk }"
    role="region"
    :aria-label="checklist.title"
    :data-push-rec="checklist.scene"
    data-home-checklist
  >
    <div class="ob-ck-hd">
      <b class="ob-ck-t">{{ checklist.title }}</b>
      <span class="ob-ck-cnt num sm">{{ checklist.doneN }} / 3</span>
      <div
        class="ob-ck-bar"
        role="progressbar"
        :aria-valuenow="checklist.doneN"
        aria-valuemin="0"
        aria-valuemax="3"
        :aria-label="t('member.home_ck_progress_aria', { done: checklist.doneN })"
      >
        <span class="ob-ck-fill" :style="{ width: checklist.pctDone + '%' }" />
      </div>
      <button
        type="button"
        class="ob-ck-dismiss"
        :data-push-rec-dismiss="checklist.scene"
        :data-push-rec-ttl="checklist.ttlMs > 0 ? checklist.ttlMs : undefined"
      >{{ checklist.dismissLabel }}</button>
    </div>
    <div class="ob-ck-list">
      <div
        v-for="row in checklist.rows"
        :key="row.key"
        class="ob-ck-row"
        :class="{ done: row.ok, 'is-pri': row.pri, 'is-opt': row.opt }"
      >
        <span class="ob-ck-ico" aria-hidden="true">{{ row.ok ? "\u2713" : "" }}</span>
        <div class="ob-ck-body">
          <div class="ob-ck-title">
            <b>{{ row.title }}</b>
            <span v-if="row.badgeHtml" style="display: contents" v-html="row.badgeHtml" />
          </div>
          <div class="ob-ck-desc sm" v-html="row.descHtml" />
        </div>
        <div v-if="row.actHtml" class="ob-ck-act" v-html="row.actHtml" />
      </div>
    </div>
  </section>
</template>
