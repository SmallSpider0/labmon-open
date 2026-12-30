<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { PeopleCardItem, PeopleHostBridge } from "../../bridge/types";

const props = defineProps<{
  card: PeopleCardItem;
  lang: Language;
  bridge: PeopleHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => props.bridge.t(key, params);
const chevSvg = computed(() => props.bridge.iconSvg?.("chev") ?? "");
const firstSlot = computed(() => props.card.slots[0] ?? null);
const moreCount = computed(() => Math.max(0, props.card.slots.length - 1));
const totalPct = (val: number) => `${Math.max(0, Math.min(100, val * 100))}%`;
const escText = (s: string): string => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const diskLineHtml = computed(() => {
  const dk = props.card.disk;
  if (!dk) return "";
  const line = escText(t("disk.person_disk_line", { total: dk.total }));
  if (dk.over) return `<span style="color: var(--bad)">${escText(t("disk.over_limit_badge"))}</span> \u00b7 ${line}`;
  return dk.heatHtml ? `${dk.heatHtml} \u00b7 ${line}` : line;
});
</script>

<template>
  <div
    class="fc pc people-card"
    :class="{ sel: card.selected }"
    :data-drw="card.href"
    tabindex="0"
    role="button"
    :aria-label="t('admin.acct_card_aria', { name: card.name })"
  >
    <div class="fc-hd">
      <span v-html="card.avatarHtml" />
      <div class="fc-t">
        <span class="fc-n">
          <b :data-tip="card.nameTip">{{ card.name }}</b>
          <span v-if="card.isMe" class="chip">{{ t("common.nav_me_short") }}</span>
        </span>
      </div>
      <span v-html="chevSvg" />
    </div>
    <span v-html="card.accountHtml" />
    <div class="slcs">
      <span class="pk sm">{{ t("admin.fops_col_servers") }}</span>
      <a
        v-if="firstSlot"
        class="slc"
        :class="{ lent: firstSlot.borrowed }"
        :href="firstSlot.href"
        :data-drw="firstSlot.href"
        :data-tip="firstSlot.tip"
      >
        <span class="cdot" :style="{ background: firstSlot.dot }" />
        <span class="server-caption">{{ firstSlot.caption }}</span>
      </a>
      <span v-else class="sm mut">{{ t("admin.acct_card_none") }}</span>
      <span v-if="moreCount > 0" class="sm mut nw">{{ t("admin.acct_card_more_slots", { n: moreCount }) }}</span>
    </div>
    <div class="people-overview">
      <template v-if="card.usage">
        <div class="usage-track" :data-tip="card.usage.tip">
          <div class="bar thin" style="flex: 1">
            <span class="bar-fill">
              <i
                v-for="(seg, idx) in card.usage.segments"
                :key="idx"
                :class="seg.cls || undefined"
                :style="{ width: totalPct(seg.val), background: seg.color }"
                :data-tip="seg.tip || undefined"
              />
            </span>
          </div>
        </div>
        <div class="sm mut usage-caption">{{ card.usage.caption }}</div>
      </template>
      <span v-else class="sm mut usage-caption">{{ t("admin.acct_card_no_usage") }}</span>
      <div v-if="card.disk" class="sm mut people-disk" :data-tip="card.disk.tip" v-html="diskLineHtml" />
    </div>
  </div>
</template>
