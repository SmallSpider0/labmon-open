<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectEscalationsContext, ProjectHostBridge } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  esc: ProjectEscalationsContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <template v-if="!esc.items.length">
    <div v-if="esc.msg" class="sm esc-msg" role="status">{{ esc.msg }}</div>
    <div v-if="esc.err" class="rn-err esc-err" role="alert">{{ esc.err }}</div>
  </template>
  <div
    v-else
    class="esc-box"
    :class="{ 'is-folded': esc.folded, 'has-blocked': esc.hasBlocked }"
    role="region"
    :aria-label="t('member.page_esc_title', { n: esc.items.length })"
  >
    <div class="esc-hd">
      <div class="esc-title">
        <span>{{ esc.hasBlocked ? "⚠ " : "" }}{{ t("member.page_esc_title", { n: esc.items.length }) }}</span>
      </div>
      <button
        type="button"
        class="btn mini-btn esc-fold-btn"
        data-esc-toggle="1"
        :aria-expanded="!esc.folded"
      >{{ t(esc.folded ? "member.page_esc_expand" : "member.page_esc_fold") }}</button>
    </div>
    <div v-if="!esc.folded" class="esc-list">
      <div
        v-for="item in esc.items"
        :key="item.key"
        class="esc-item"
        :class="item.isBlocked ? 'is-blocked' : 'is-partial'"
        :data-esc-item="item.key"
      >
        <div class="esc-meta">
          <div class="esc-badges">
            <span class="badge tag-sm" :class="item.holdingCls">{{ item.holdingLabel }}</span>
            <span class="badge b-mute tag-sm">{{ item.reasonLabel }}</span>
            <span v-if="item.relTime" class="sm mut esc-time" :data-tip="item.updatedTip">{{ item.relTime }}</span>
          </div>
          <button
            v-if="esc.writable"
            type="button"
            class="btn mini-btn esc-resolve-btn"
            data-esc-resolve="1"
            :data-pid="esc.projectId"
            :data-key="item.key"
            :disabled="item.busy"
          >{{ t(item.busy ? "member.page_esc_resolving" : "member.page_esc_resolve") }}</button>
        </div>
        <div class="esc-body">
          <div class="esc-summary">{{ item.summary }}</div>
          <div class="sm mut esc-ask">{{ t("member.page_esc_ask") }}{{ item.ask }}</div>
        </div>
      </div>
    </div>
    <div v-if="esc.err" class="rn-err esc-err" role="alert">{{ esc.err }}</div>
    <div v-if="esc.msg" class="sm esc-msg" role="status">{{ esc.msg }}</div>
  </div>
</template>
