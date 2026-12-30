<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, onUpdated, ref, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { DiskHostBridge, DiskHostContext } from "../../bridge/types";
import FilterMenu, { type FilterMenuOption } from "../../components/FilterMenu.vue";
import MorphHtml from "../../components/MorphHtml.vue";
import { createActiveTabScroller } from "../../utils/scrollActiveTab";
import DiskWideTable from "./DiskWideTable.vue";

const props = defineProps<{
  lang: Language;
  context: DiskHostContext;
  bridge: DiskHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const tabsTarget = ref<HTMLElement | null>(null);
const tabsFallback = ref<HTMLElement | null>(null);
const domainMenuOpen = ref(false);
const tabScroller = createActiveTabScroller();
let hiTimer: ReturnType<typeof setTimeout> | null = null;
let hiRaf = 0;
let lastFocusKey = "";

const clearDriveHiTimer = () => {
  if (hiRaf && typeof cancelAnimationFrame === "function") cancelAnimationFrame(hiRaf);
  if (hiTimer) clearTimeout(hiTimer);
  hiRaf = 0;
  hiTimer = null;
};

const focusDriveCard = () => {
  const pid = props.context.focusDrivePool || "";
  if (props.context.activeTab !== "drive" || !pid) {
    lastFocusKey = "";
    return;
  }
  const key = `${pid}:${props.context.focusToken ?? 0}`;
  if (key === lastFocusKey) return;
  void nextTick(() => {
    const runFocus = () => {
      const escId = typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(pid)
        : pid.replace(/["\\]/g, "\\$&");
      const target = document.querySelector(`[data-drive-pool="${escId}"]`) as HTMLElement | null;
      if (!target) return;
      lastFocusKey = key;
      target.scrollIntoView?.({ block: "start" });
      target.classList?.remove("jump-hi");
      void target.offsetWidth;
      target.classList?.add("jump-hi");
      if (hiTimer) clearTimeout(hiTimer);
      hiTimer = setTimeout(() => { target.classList?.remove("jump-hi"); hiTimer = null; }, 950);
    };
    if (typeof requestAnimationFrame === "function") {
      if (hiRaf && typeof cancelAnimationFrame === "function") cancelAnimationFrame(hiRaf);
      hiRaf = requestAnimationFrame(() => { hiRaf = 0; runFocus(); });
    } else {
      runFocus();
    }
  });
};

const resolveTabsTarget = () => {
  const el = document.getElementById("v2-disk-tabs");
  tabsTarget.value = el && el.isConnected ? el : null;
};

const scrollActiveTab = () => {
  tabScroller.schedule(tabsTarget.value || tabsFallback.value);
};

const showTabs = computed(() => props.context.tabs.length > 1);
const showDomainSeg = computed(() => props.context.domains.length > 1 && props.context.domains.length <= 5);
const showDomainMenu = computed(() => props.context.domains.length > 5);
const domainOptions = computed<FilterMenuOption[]>(() =>
  props.context.domains.map((dm) => ({ value: dm.id, label: dm.label })),
);

const onTabClick = (ev: MouseEvent, href: string) => {
  if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
  ev.preventDefault();
  props.bridge.nav(href);
};

const onSelectDomain = (id: string) => {
  domainMenuOpen.value = false;
  if (id) props.bridge.selectDomain(id);
};

onMounted(() => { resolveTabsTarget(); props.bridge.syncTopHeight?.(); scrollActiveTab(); focusDriveCard(); });
onUpdated(() => { props.bridge.syncTopHeight?.(); props.bridge.onFlush?.(); });
watch([() => props.context.activeTab, () => props.context.tabs.length, () => tabsTarget.value, () => props.lang], () => {
  resolveTabsTarget();
  scrollActiveTab();
});
watch([() => props.context.activeTab, () => props.context.focusDrivePool, () => props.context.focusToken, () => props.context.driveHtml], focusDriveCard);
onBeforeUnmount(() => { clearDriveHiTimer(); tabScroller.cancel(); });
</script>

<template>
  <template v-if="showTabs">
    <Teleport :to="tabsTarget || tabsFallback || 'body'" :disabled="!tabsTarget">
      <a
        v-for="tb in context.tabs"
        :key="tb.key"
        class="ftab"
        :class="{ on: tb.active }"
        :href="tb.href"
        @click="onTabClick($event, tb.href)"
      >{{ tb.label }}<span v-if="tb.badgeText" class="ct" :class="{ bad: tb.badgeBad }">{{ tb.badgeText }}</span></a>
    </Teleport>
    <div v-if="!tabsTarget" ref="tabsFallback" class="ftabs" />
  </template>

  <MorphHtml v-if="context.activeTab === 'drive'" :html="context.driveHtml" :morph="bridge.morphHtml" />
  <template v-else>
    <div v-if="!context.hasDisk" class="card empty">
      {{ t(context.live && !context.isAdmin ? "disk.ov_empty_member" : "disk.ov_empty_admin") }}
    </div>
    <template v-else>
      <div v-if="showDomainSeg" class="stg-dom-bar">
        <span class="sm mut">{{ t("disk.domain_label") }}</span>
        <div class="seg" role="radiogroup" :aria-label="t('disk.domain_aria')">
          <button
            v-for="dm in context.domains"
            :key="dm.id"
            type="button"
            role="radio"
            :aria-checked="dm.id === context.activeDomainId"
            :class="{ on: dm.id === context.activeDomainId }"
            :data-stg-domain="dm.id"
            @click.stop="onSelectDomain(dm.id)"
          >{{ dm.label }}</button>
        </div>
      </div>
      <div v-else-if="showDomainMenu" class="stg-dom-bar">
        <span class="sm mut">{{ t("disk.domain_label") }}</span>
        <FilterMenu
          menu-key="stg:domain"
          :value="context.activeDomainId"
          :all-label="context.activeDomainLabel"
          :options="domainOptions"
          :open="domainMenuOpen"
          :lang="lang"
          :t="t"
          :aria-label="t('disk.domain_aria')"
          btn-cls="fm-sm"
          :on-toggle="() => { domainMenuOpen = !domainMenuOpen; }"
          :on-close="() => { domainMenuOpen = false; }"
          :on-select="onSelectDomain"
          :on-fit-pops="bridge.fitPops"
          :on-hide-tip="bridge.hideTip"
        />
      </div>

      <MorphHtml v-if="context.overviewHtml" :html="context.overviewHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <MorphHtml v-if="context.publicHtml" :html="context.publicHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />

      <section
        v-if="context.workspaceMode === 'table' && context.wideTable"
        class="card stg-ws-card"
        data-stg-tm="1"
        :data-tm-depth="context.workspaceDepth"
        :data-tm-mode="context.workspaceColorMode"
        data-tm-view="table"
      >
        <div class="chd wrap stg-ws-hd">
          <b>{{ context.workspaceTitle }}</b>
          <span v-if="context.workspaceHelpHtml" v-html="context.workspaceHelpHtml" />
          <span class="sp" />
          <MorphHtml cls="stg-ws-ctrl" :html="context.workspaceCtrlHtml" :morph="bridge.morphHtml" />
        </div>
        <MorphHtml v-if="context.workspaceZoomHtml" :html="context.workspaceZoomHtml" :morph="bridge.morphHtml" />
        <MorphHtml v-if="context.workspaceErrHtml" :html="context.workspaceErrHtml" :morph="bridge.morphHtml" />
        <DiskWideTable :table="context.wideTable" :lang="lang" :bridge="bridge" />
      </section>
      <MorphHtml v-else-if="context.workspaceBodyHtml" :html="context.workspaceBodyHtml" :morph="bridge.morphHtml" />
    </template>
  </template>
</template>
