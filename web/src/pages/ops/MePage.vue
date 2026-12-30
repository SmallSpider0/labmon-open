<script setup lang="ts">
import { onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { MeHostContext, OpsHostBridge } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  context: MeHostContext;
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
  <div class="account-content">
    <div v-if="context.mode === 'offline'" class="card">
      <div class="empty">{{ t("member.acct_me_offline") }}</div>
    </div>
    <template v-else>
      <section class="card">
        <div class="acc-hd">
          <button
            v-if="context.avPick"
            type="button"
            class="acc-av-btn"
            data-acc="av-pick"
            :aria-label="t('member.acct_av_change_aria')"
            :data-tip="t('member.acct_av_change_tip')"
            :disabled="context.avBusy"
          >
            <span v-html="context.avHtml" />
            <span class="acc-av-ov" aria-hidden="true">{{ t("member.acct_av_change_short") }}</span>
          </button>
          <span v-else v-html="context.avHtml" />
          <input
            v-if="context.avPick"
            id="acavfile"
            type="file"
            data-avfile
            accept="image/png,image/jpeg,image/webp"
            hidden
          >
          <div class="who">
            <div class="acc-name">
              <b>{{ context.name }}</b>
              <span class="badge" :class="context.isAdmin ? 'b-ok' : 'b-mute'">{{ context.roleLabel }}</span>
              <span v-if="context.entryLabel" class="badge b-mute">{{ context.entryLabel }}</span>
            </div>
            <div class="sm mut acc-can">{{ context.canText }}</div>
            <div v-if="context.summaryText" class="sm mut acc-summary">{{ context.summaryText }}</div>
          </div>
          <div v-if="context.isAccount" class="acc-hd-actions">
            <span v-if="context.actionsMenuHtml" v-html="context.actionsMenuHtml" />
            <button type="button" class="btn" data-acc="out">
              <span v-html="context.logoutIconHtml" />{{ t("member.acct_me_logout") }}
            </button>
          </div>
        </div>
        <div v-if="context.avPreview" class="av-prev" role="status">
          <span class="uav s has-av" aria-hidden="true">
            <img class="av-img" :src="context.avPreview.src" alt="">
          </span>
          <span class="sm">{{ context.avPreview.label }}</span>
          <span class="sp" />
          <button
            type="button"
            class="btn pri mini-btn"
            data-acc="av-save"
            :disabled="context.avPreview.busy"
          >{{ context.avPreview.saveLabel }}</button>
          <button
            type="button"
            class="btn mini-btn"
            data-acc="av-cancel"
            :disabled="context.avPreview.busy"
          >{{ t("member.acct_cancel") }}</button>
        </div>
        <MorphHtml
          v-if="context.feedbackHtml"
          :html="context.feedbackHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
        <div v-if="context.loadErr" class="rn-err">{{ context.loadErr }}</div>
      </section>

      <MorphHtml
        v-for="(secHtml, idx) in context.sections"
        :key="`${context.tab}:${idx}`"
        :html="secHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />

      <section v-if="context.tokFold" class="card">
        <details class="dfold tok-fold" data-tokfold :open="context.tokFold.open">
          <summary class="tok-sum">
            <b>{{ context.tokFold.summary }}</b>
            <span class="sm mut">{{ context.tokFold.meta }}</span>
          </summary>
          <div class="tok-body">
            <div class="row wrap" style="gap: 8px; align-items: center; margin-bottom: 8px" v-html="context.tokFold.headHtml" />
            <MorphHtml
              :html="context.tokFold.bodyHtml"
              :morph="bridge.morphHtml"
              :on-applied="bridge.onFlush"
            />
          </div>
        </details>
      </section>

      <div v-if="context.mode === 'token-ro'" class="card">
        <div class="empty">{{ t("member.acct_me_token_ro") }}</div>
      </div>
    </template>
  </div>
</template>
