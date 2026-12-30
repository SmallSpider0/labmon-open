<script setup lang="ts">
import { computed, ref } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewTlCtlContext } from "../../bridge/types";
import FilterMenu, { type FilterMenuOption } from "../../components/FilterMenu.vue";

const props = defineProps<{
  lang: Language;
  ctl: OverviewTlCtlContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const poolMenuOpen = ref(false);

const showPoolSeg = computed(() => props.ctl.showPoolFilter && props.ctl.poolGroups.length <= 5);
const showPoolMenu = computed(() => props.ctl.showPoolFilter && props.ctl.poolGroups.length > 5);

const poolOptions = computed<FilterMenuOption[]>(() => [
  { value: "", label: t("member.home_log_days_all") },
  ...props.ctl.poolGroups.map((g) => ({ value: g.key, label: g.label })),
]);

const onSelectPool = (key: string) => {
  poolMenuOpen.value = false;
  props.bridge.selectTlPool(key);
};
</script>

<template>
  <div id="tlctl" class="tl-ctl" data-own="1" data-v2-owned="1">
    <div v-if="showPoolSeg" class="seg" role="group" :aria-label="t('member.home_tl_pool_filter_aria')">
      <button
        type="button"
        data-tlpool=""
        :class="{ on: !ctl.pool }"
        @click.stop="onSelectPool('')"
      >{{ t("member.home_log_days_all") }}</button>
      <button
        v-for="g in ctl.poolGroups"
        :key="g.key"
        type="button"
        :data-tlpool="g.key"
        :class="{ on: ctl.pool === g.key }"
        @click.stop="onSelectPool(g.key)"
      >{{ g.label }}</button>
    </div>
    <FilterMenu
      v-else-if="showPoolMenu"
      menu-key="tl:pool"
      :value="ctl.pool"
      :all-label="t('member.home_log_days_all')"
      :options="poolOptions"
      :open="poolMenuOpen"
      :lang="lang"
      :t="t"
      :aria-label="t('member.home_tl_pool_filter_aria')"
      btn-cls="fm-sm"
      :on-toggle="() => { poolMenuOpen = !poolMenuOpen; }"
      :on-close="() => { poolMenuOpen = false; }"
      :on-select="onSelectPool"
      :on-fit-pops="bridge.fitPops"
      :on-hide-tip="bridge.hideTip"
    />
    <div v-if="ctl.hasFarPlan" class="seg tl-far-seg" role="group" :aria-label="t('member.home_tl_far_aria')">
      <button
        type="button"
        data-tl-far-mode="agg"
        :class="{ on: ctl.tlFar !== 'detail' }"
        :aria-pressed="ctl.tlFar !== 'detail'"
        @click.stop="bridge.setTlFarMode('agg')"
      >{{ t("member.home_tl_far_agg") }}</button>
      <button
        type="button"
        data-tl-far-mode="detail"
        :class="{ on: ctl.tlFar === 'detail' }"
        :aria-pressed="ctl.tlFar === 'detail'"
        @click.stop="bridge.setTlFarMode('detail')"
      >{{ t("member.home_tl_far_detail") }}</button>
    </div>
    <button
      v-if="!ctl.showHost && ctl.canHideIdle && ctl.idleCount > 0"
      type="button"
      class="lnk sm"
      data-tlidle
      :aria-pressed="ctl.hideIdle"
      @click.stop="bridge.toggleTlIdle()"
    >{{ t(ctl.hideIdle ? "member.home_tl_idle_hidden_btn" : "member.home_tl_idle_hide_btn", { n: ctl.hideIdle ? ctl.hiddenIdle : ctl.idleCount }) }}</button>
    <span
      v-else-if="ctl.showHost && ctl.canHideIdle && ctl.hideIdle && ctl.hiddenIdle > 0"
      class="sm mut"
    >{{ t("member.home_tl_idle_hidden_note", { n: ctl.hiddenIdle }) }}</span>
    <span v-if="ctl.occHintHtml" v-html="ctl.occHintHtml" />
  </div>
</template>
