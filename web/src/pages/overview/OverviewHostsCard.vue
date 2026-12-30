<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewHostsContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import OverviewPoolStrip from "./OverviewPoolStrip.vue";

const props = defineProps<{
  lang: Language;
  hosts: OverviewHostsContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const chevSvg = computed(() => props.bridge.iconSvg?.("chev") ?? "");
</script>

<template>
  <div class="card">
    <div class="chd wrap">
      <b>{{ hosts.title }}</b>
      <span v-if="hosts.helpHtml" style="display: contents" v-html="hosts.helpHtml" />
      <span v-if="hosts.sumText" class="sm mut nw">{{ hosts.sumText }}</span>
      <span class="sp" />
      <span v-if="hosts.scopeSegHtml" style="display: contents" v-html="hosts.scopeSegHtml" />
      <div v-if="hosts.showModeSeg" class="seg home-hseg" role="group" :aria-label="t('member.home_hosts_density_aria')">
        <button
          type="button"
          data-hact="host-mode"
          data-v="compact"
          :class="{ on: hosts.mode === 'compact' }"
          :aria-pressed="hosts.mode === 'compact'"
        >{{ t("member.home_mode_compact") }}</button>
        <button
          type="button"
          data-hact="host-mode"
          data-v="card"
          :class="{ on: hosts.mode === 'card' }"
          :aria-pressed="hosts.mode === 'card'"
        >{{ t("member.home_mode_card") }}</button>
      </div>
      <a class="sm nw" href="#/hosts">{{ t("member.home_all_hosts_more") }}</a>
    </div>

    <OverviewPoolStrip v-if="hosts.poolStrip" :lang="lang" :strip="hosts.poolStrip" :bridge="bridge" />

    <template v-if="hosts.hasHosts">
      <template v-if="hosts.hasPoolGroup">
        <div v-for="pg in hosts.groups" :key="pg.key" class="hpool" :data-mk="'hp:' + pg.key">
          <div
            class="hpool-gh"
            :class="{ fold: pg.folded }"
            data-fscope="home"
            :data-pfold="'tbl:' + pg.key"
            role="button"
            tabindex="0"
            :aria-expanded="!pg.folded"
          >
            <span class="pgh-in">
              <span style="display: contents" v-html="chevSvg" />
              <b>{{ pg.label }}</b>
              <span class="sm mut">{{ pg.metaText }}</span>
              <span v-if="pg.folded" class="sm mut">{{ t("member.home_folded_paren") }}</span>
            </span>
          </div>
          <MorphHtml v-if="!pg.folded" :html="pg.listHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
        </div>
      </template>
      <MorphHtml v-else :html="hosts.flatListHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />

      <div v-if="hosts.moreMode" class="hmore-bar">
        <button
          type="button"
          class="lnk sm"
          data-hact="hosts-more"
          :aria-expanded="hosts.moreMode === 'collapse'"
        >{{ t(hosts.moreMode === "collapse" ? "member.home_hosts_collapse" : "member.home_hosts_expand_rest", { n: hosts.moreCount }) }}</button>
        <span class="sm mut">&middot;</span>
        <a class="sm" href="#/hosts">{{ t("member.home_all_hosts_more") }}</a>
      </div>
    </template>
    <div v-else class="empty" v-html="hosts.emptyHtml" />

    <div v-if="hosts.endedBodyHtml" style="border-top: 1px solid var(--line); padding: 8px 14px">
      <details class="dfold" data-fold="ephEnd" :open="hosts.endedOpen">
        <summary class="row wrap" style="gap: 8px; align-items: center">
          <span class="sm mut">{{ hosts.endedTitle }}</span>
          <span class="sm mut">{{ hosts.endedHint }}</span>
        </summary>
        <MorphHtml style="margin-top: 8px" :html="hosts.endedBodyHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      </details>
    </div>
  </div>
</template>
