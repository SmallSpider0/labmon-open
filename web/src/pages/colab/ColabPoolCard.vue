<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { ColabHostBridge, ColabPoolCardModel } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  card: ColabPoolCardModel;
  bridge: ColabHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const validSegs = computed(() =>
  props.card.slimBar.segs.filter((s) => Number.isFinite(s.w) && s.w > 0),
);

const sumW = computed(() =>
  Math.min(100, validSegs.value.reduce((acc, s) => acc + s.w, 0)),
);
</script>

<template>
  <div class="card pool-card colab-pool-card" :data-colab-pool="card.poolId">
    <div class="pool-top">
      <div class="chd wrap pool-top-hd">
        <span class="pool-top-l">
          <b>{{ card.label }}</b>
          <span v-if="card.helpHtml" v-html="card.helpHtml" />
          <button
            v-if="card.poolId"
            type="button"
            class="copy-id sm"
            :data-copy="card.poolId"
            :aria-label="t('common.copy_id_aria', { id: card.poolId })"
            :data-tip="t('common.copy_id_tip')"
          >{{ card.poolId }}</button>
          <span
            :class="card.topKeyTag.cls"
            :data-colab-ro="card.topKeyTag.ro ? '1' : undefined"
            :data-colab-drive-badge="card.topKeyTag.driveBadgePid || undefined"
            :data-tip="card.topKeyTag.tip || undefined"
          >{{ card.topKeyTag.text }}</span>
        </span>
        <span class="pool-top-r">
          <MorphHtml
            tag="span"
            cls="colab-top-acts"
            :html="card.topActsHtml"
            :morph="bridge.morphHtml"
            :on-applied="bridge.onFlush"
          />
        </span>
      </div>
      <div class="pool-top-sub colab-pool-sub sm mut">
        <template v-for="(part, idx) in card.subParts" :key="part.key">
          <template v-if="idx > 0"> · </template>
          <span
            v-if="part.kind === 'span'"
            :class="part.cls || undefined"
            :data-colab-drive-badge="part.driveBadgePid || undefined"
            :data-colab-cap="part.capPid || undefined"
            :data-tip="part.tip || undefined"
          >{{ part.text }}</span>
          <template v-else-if="part.kind === 'code-tpl'">{{ part.before }}<code v-if="part.code">{{ part.code }}</code>{{ part.after }}</template>
          <template v-else>{{ part.text }}</template>
        </template>
      </div>
      <div class="pool-slim-bar">
        <div class="bar sm">
          <span v-if="validSegs.length" class="bar-fill" :style="{ width: `${sumW}%` }">
            <i
              v-for="seg in validSegs"
              :key="seg.key"
              :class="seg.cls || undefined"
              :style="{
                flex: `${seg.w} 1 0`,
                backgroundColor: seg.bg,
                opacity: seg.op != null && seg.op !== 1 ? seg.op : undefined,
              }"
              :data-tip="seg.tip || undefined"
            />
          </span>
        </div>
        <div class="pbar-leg colab-slim-leg sm mut">
          <span :class="{ 'is-zero': !card.slimBar.runSlots }"><i class="dot" style="background: var(--accent)" />{{ t("colab.pc_leg_run", { n: card.slimBar.runSlots }) }}</span>
          <span :class="{ 'is-zero': !card.slimBar.warmIdleSlots }"><i class="dot" style="background: var(--ok); opacity: .72" />{{ t("colab.pc_leg_warm", { n: card.slimBar.warmIdleSlots }) }}</span>
          <span :class="{ 'is-zero': !card.slimBar.grabSub }"><i class="dot" style="background: var(--warn)" />{{ t("colab.pc_leg_sub", { n: card.slimBar.grabSub }) }}</span>
          <span :class="{ 'is-zero': !card.slimBar.extCnt }"><i class="dot hatch" style="background: var(--muted)" />{{ t("colab.pc_leg_ext", { n: card.slimBar.extCnt }) }}</span>
          <span class="sp" />
          <span class="num">{{ t("colab.pc_leg_cap", { cap: card.slimBar.effCap }) }}</span>
        </div>
      </div>
    </div>
    <MorphHtml
      v-if="card.manualBannerHtml"
      :html="card.manualBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <div v-if="card.showActionsMissing" class="lanbar ro-notice">{{ t("colab.actions_missing") }}</div>
    <div
      v-if="card.obsRoNote"
      class="lanbar ro-notice"
      style="margin: 8px 14px 0"
      data-colab-ro-note="1"
    >{{ card.obsRoNote }}</div>
    <MorphHtml
      v-else-if="card.supplyBannerHtml"
      :html="card.supplyBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="card.upgradeBannerHtml"
      :html="card.upgradeBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="card.driveStripHtml"
      :html="card.driveStripHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="card.cliHintHtml"
      :html="card.cliHintHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="card.grabPanelHtml"
      :html="card.grabPanelHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="card.checklistHtml"
      :html="card.checklistHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <div class="pool-ws-grid">
      <MorphHtml
        cls="pool-ws-left"
        :html="card.leftBodyHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        cls="pool-ws-right"
        :html="card.rightHistHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
    </div>
    <MorphHtml
      cls="pool-bottom"
      :html="card.bottomHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
  </div>
</template>
