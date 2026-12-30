<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectJobsContext } from "../../bridge/types";
import FilterMenu, { type FilterMenuOption } from "../../components/FilterMenu.vue";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  jobs: ProjectJobsContext;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const openMenu = ref<"jlane" | "gfilt" | null>(null);

watch(
  () => [props.jobs.open, props.jobs.inner?.laneUseMenu, props.jobs.inner?.groupUseMenu],
  ([open, useLane, useGroup]) => {
    if (!open || (openMenu.value === "jlane" && !useLane) || (openMenu.value === "gfilt" && !useGroup)) {
      openMenu.value = null;
    }
  },
);

watch(openMenu, (key) => {
  props.bridge.onMenuState?.(key);
});

onBeforeUnmount(() => {
  if (openMenu.value) props.bridge.onMenuState?.(null);
});

const laneMenuOptions = computed<FilterMenuOption[]>(() =>
  (props.jobs.inner?.laneOptions ?? []).map((o) => ({
    value: o.value,
    label: o.label,
    search: o.search || undefined,
  })),
);

const groupMenuOptions = computed<FilterMenuOption[]>(() =>
  (props.jobs.inner?.groupOptions ?? []).map((o) => ({
    value: o.value,
    label: o.label,
    dot: o.dot || undefined,
    search: o.search || undefined,
  })),
);

function onToggle(ev: Event): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (!el || el.open === props.jobs.open) return;
  props.bridge.onToggleDetails("jobs", el.open);
}

function toggleMenu(key: string): void {
  const k = key === "jlane" ? "jlane" : "gfilt";
  openMenu.value = openMenu.value === k ? null : k;
}

function onSelectLane(val: string): void {
  openMenu.value = null;
  props.bridge.onJobFilter?.("lane", val);
}

function onSelectGroup(val: string): void {
  openMenu.value = null;
  props.bridge.onJobFilter?.("group", val);
}
</script>

<template>
  <details
    class="jobs"
    :open="jobs.open"
    @toggle="onToggle"
  >
    <summary>{{ t("member.page_jdet_sum", { n: jobs.total }) }}</summary>
    <div class="lazy-body">
      <template v-if="jobs.open && jobs.inner">
        <div class="row" style="flex-wrap: wrap; gap: 8px; margin-top: 6px">
          <div class="seg" :class="{ 'jdet-status': jobs.inner.isLite }">
            <button
              v-for="st in jobs.inner.statuses"
              :key="st.key"
              type="button"
              :data-jstatus="jobs.inner.isLite ? st.key : undefined"
              :data-f="jobs.inner.isLite ? undefined : st.key"
              :class="{ on: st.active }"
              :aria-pressed="jobs.inner.isLite ? st.active : undefined"
            >{{ st.label }}</button>
          </div>
          <div class="jsearch">
            <input
              type="search"
              data-jq
              :value="jobs.inner.q"
              :placeholder="t('member.page_jdet_search_ph')"
              :aria-label="t('member.page_jdet_search_aria')"
            >
            <button
              type="button"
              class="jsearch-x"
              data-jq-clear
              :title="t('member.page_jdet_clear')"
              :aria-label="t('member.page_jdet_clear')"
              :style="jobs.inner.q ? undefined : 'display: none'"
            >×</button>
          </div>

          <div v-if="jobs.inner.laneOptions.length" id="jdet-lfilt">
            <FilterMenu
              v-if="jobs.inner.laneUseMenu"
              menu-key="jlane"
              :value="jobs.inner.laneValue"
              :options="laneMenuOptions"
              :open="openMenu === 'jlane'"
              :lang="lang"
              :t="t"
              :prefix="t('member.page_jdet_lane_pfx')"
              :all-label="t('member.page_jdet_lane_all_n', { n: jobs.inner.laneOptions.length - 1 })"
              :aria-label="t('member.page_jdet_lane_aria')"
              :search-placeholder="t('member.page_jdet_lane_search')"
              :on-toggle="toggleMenu"
              :on-close="() => { openMenu = null; }"
              :on-select="onSelectLane"
              :on-fit-pops="() => bridge.onFitMenu?.('jlane')"
              :on-hide-tip="() => bridge.hideTip?.()"
            />
            <div v-else class="gfilt" role="group" :aria-label="t('member.page_jdet_lane_aria')">
              <button
                v-for="opt in jobs.inner.laneOptions"
                :key="opt.value"
                type="button"
                :data-jlane="opt.value"
                :class="{ on: jobs.inner.laneValue === opt.value }"
              >{{ opt.label }}</button>
            </div>
          </div>

          <div v-if="jobs.inner.groupOptions.length" id="jdet-gfilt">
            <FilterMenu
              v-if="jobs.inner.groupUseMenu"
              menu-key="gfilt"
              :value="jobs.inner.groupValue"
              :options="groupMenuOptions"
              :open="openMenu === 'gfilt'"
              :lang="lang"
              :t="t"
              :prefix="t('member.page_grp_title')"
              :all-label="t('member.page_tl_hf_all', { n: jobs.inner.groupOptions.length - 1 })"
              :aria-label="t('member.page_jdet_gfilt_aria')"
              :search-placeholder="t('member.page_jdet_gfilt_search')"
              :on-toggle="toggleMenu"
              :on-close="() => { openMenu = null; }"
              :on-select="onSelectGroup"
              :on-fit-pops="() => bridge.onFitMenu?.('gfilt')"
              :on-hide-tip="() => bridge.hideTip?.()"
            />
            <div v-else class="gfilt">
              <button
                v-for="opt in jobs.inner.groupOptions"
                :key="opt.value"
                type="button"
                :data-g="opt.value"
                :class="{ on: jobs.inner.groupValue === opt.value }"
              ><span v-if="opt.dot" class="dot" :style="{ background: opt.dot }" />{{ opt.label }}</button>
            </div>
          </div>
        </div>

        <div v-if="jobs.inner.isLite && jobs.inner.net" id="jdet-body">
          <div v-if="jobs.inner.net.focusNote" class="sm mut jdet-note" role="status">{{ jobs.inner.net.focusNote }}</div>
          <div v-if="jobs.inner.net.err" class="sm jdet-note" role="alert">
            <span class="jdet-err">{{ t("member.page_jdet_load_err", { msg: jobs.inner.net.err }) }}</span>
            <button type="button" class="btn" data-jretry>{{ t("member.page_retry") }}</button>
          </div>
          <div v-if="!jobs.inner.net.loaded && (jobs.inner.net.loading || !jobs.inner.net.err)" class="sm mut jdet-empty" role="status">
            {{ t("member.page_jdet_loading") }}
          </div>
          <template v-else-if="jobs.inner.net.loaded && !jobs.inner.net.rows.length">
            <div class="sm mut jdet-empty">{{ jobs.inner.net.emptyText }}</div>
            <div v-if="jobs.inner.net.showZeroPrev" class="jdet-pager">
              <span class="sm mut num">{{ t("member.page_jdet_page_zero") }}</span>
              <span class="sp" />
              <button type="button" class="btn" data-jpage="prev" :disabled="jobs.inner.net.loading">{{ t("member.page_jdet_prev") }}</button>
            </div>
          </template>
          <template v-else-if="jobs.inner.net.loaded">
            <div class="scroll">
              <table class="jdet jdet-net">
                <tbody>
                  <tr class="m-hd">
                    <th>{{ t("member.page_jdet_th_job") }}</th>
                    <th>{{ t("member.page_jdet_th_st") }}</th>
                    <th class="r">{{ t("member.page_jdet_th_est") }}</th>
                    <th class="r">{{ t("member.page_jdet_th_used") }}</th>
                    <th class="r hide-sm">{{ t("member.page_jdet_th_start") }}</th>
                    <th class="r">{{ t("member.page_jdet_th_end") }}</th>
                    <th class="hide-sm">{{ t("member.page_jdet_th_out") }}</th>
                  </tr>
                  <tr
                    v-for="r in jobs.inner.net.rows"
                    :id="r.domId"
                    :key="r.domId + ':' + r.idx"
                    :data-jidx="r.idx"
                    :data-job-lane="r.lane"
                    :data-job-id="r.id"
                    :class="{ run: r.running, hl: r.hl }"
                  >
                    <td class="mono">
                      <span class="dot" :style="{ background: r.color }" /> {{ r.id }}<template v-if="r.gpuBadge"> <span class="badge b-mute tag-sm num">{{ r.gpuBadge }}</span></template><template v-if="r.ltBtnHtml"> <span style="display: contents" v-html="r.ltBtnHtml" /></template>
                      <div v-if="r.laneSub" class="sm mut ell jdet-lane">{{ r.laneSub }}</div>
                      <div v-if="r.vramHtml" class="sm jdet-vram" v-html="r.vramHtml" />
                      <span v-if="r.drHtml" style="display: contents" v-html="r.drHtml" />
                      <span v-if="r.blkHtml" style="display: contents" v-html="r.blkHtml" />
                      <div v-if="r.artText" class="sm mut ell jdet-art" :data-tip="r.artTip">{{ r.artText }}</div>
                    </td>
                    <td>
                      <span style="display: contents" v-html="r.statusBadgeHtml" /><template v-if="r.migBadgeHtml"> <span style="display: contents" v-html="r.migBadgeHtml" /></template><template v-if="r.prog"> <span class="sm num mut nw">{{ r.prog }}</span></template><template v-if="r.execTxt"> <span class="sm mut nw" :data-exec-loc="r.execPool ? '1' : undefined">{{ r.execTxt }}</span></template>
                    </td>
                    <td class="r" :data-label="t('member.page_jdet_dl_est')" v-html="r.estHtml" />
                    <td class="r" :data-label="t('member.page_jdet_dl_used')">{{ r.usedText }}</td>
                    <td class="r hide-sm">{{ r.startText }}</td>
                    <td class="r" :data-label="t('member.page_jdet_dl_end')">{{ r.endText }}</td>
                    <td class="mono ell hide-sm" :class="r.outCls" style="max-width: 340px" :data-tip="r.outTip || undefined">{{ r.outTxt }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="jdet-pager">
              <span class="sm mut num">{{ jobs.inner.net.rangeText }}</span>
              <span v-if="jobs.inner.net.loading" class="sm mut">{{ t("member.page_jdet_loading") }}</span>
              <span class="sp" />
              <button type="button" class="btn" data-jpage="prev" :disabled="!jobs.inner.net.canPrev">{{ t("member.page_jdet_prev") }}</button>
              <span class="sm mut num">{{ jobs.inner.net.pageText }}</span>
              <button type="button" class="btn" data-jpage="next" :disabled="!jobs.inner.net.canNext">{{ t("member.page_jdet_next") }}</button>
            </div>
          </template>
        </div>
        <MorphHtml v-else id="jdet-body" :html="jobs.inner.legacyBodyHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      </template>
    </div>
  </details>
</template>
