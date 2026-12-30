<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, onUpdated, ref, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { DiskHostBridge, DiskHostContext } from "../../bridge/types";
import FilterMenu, { type FilterMenuOption } from "../../components/FilterMenu.vue";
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

onMounted(() => { resolveTabsTarget(); props.bridge.syncTopHeight?.(); scrollActiveTab(); });
onUpdated(() => props.bridge.syncTopHeight?.());
watch([() => props.context.activeTab, () => props.context.tabs.length, () => tabsTarget.value, () => props.lang], () => {
  resolveTabsTarget();
  scrollActiveTab();
});
onBeforeUnmount(() => tabScroller.cancel());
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

  <div v-if="context.activeTab === 'drive'" v-html="context.driveHtml" />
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
            @click="onSelectDomain(dm.id)"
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

      <div v-if="context.overviewHtml" v-html="context.overviewHtml" />
      <div v-if="context.publicHtml" v-html="context.publicHtml" />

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
          <div class="stg-ws-ctrl" v-html="context.workspaceCtrlHtml" />
        </div>
        <div v-if="context.workspaceZoomHtml" v-html="context.workspaceZoomHtml" />
        <div v-if="context.workspaceErrHtml" v-html="context.workspaceErrHtml" />
        <DiskWideTable :table="context.wideTable" :lang="lang" :bridge="bridge" />
      </section>
      <div v-else-if="context.workspaceBodyHtml" v-html="context.workspaceBodyHtml" />
    </template>
  </template>
</template>
