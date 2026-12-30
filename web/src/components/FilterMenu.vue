<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import type { Language } from "../../../labmon/types/api.generated";

export interface FilterMenuOption {
  readonly value: string;
  readonly label: string;
  readonly display?: string;
  readonly search?: string;
  readonly count?: number | string | null;
  readonly dot?: string;
  readonly disabled?: boolean;
}

const props = defineProps<{
  menuKey: string;
  value: string;
  options: ReadonlyArray<FilterMenuOption>;
  open: boolean;
  lang: Language;
  t: (key: string, params?: Readonly<Record<string, unknown>>) => string;
  prefix?: string;
  allLabel?: string;
  ariaLabel?: string;
  searchPlaceholder?: string;
  searchThreshold?: number;
  dimAttr?: string;
  wrapCls?: string;
  btnCls?: string;
  popCls?: string;
  onToggle?: (key: string) => void;
  onClose?: (refocus: boolean) => void;
  onSelect?: (val: string) => void;
  onFitPops?: () => void;
  onHideTip?: () => void;
}>();

const rootRef = ref<HTMLElement | null>(null);
const btnRef = ref<HTMLButtonElement | null>(null);
const searchRef = ref<HTMLInputElement | null>(null);
const listRef = ref<HTMLElement | null>(null);
const query = ref("");

const btnId = computed(() => `fm-${props.menuKey.replace(/[^a-zA-Z0-9_-]/g, "_")}`);
const panelId = computed(() => `${btnId.value}-panel`);
const sep = computed(() => (props.lang === "en" ? ": " : "\uff1a"));
const active = computed(() => props.value !== "");
const showSearch = computed(() => props.options.length > (props.searchThreshold ?? 8));
const searchTarget = computed(() => { void props.lang; return props.prefix || props.t("common.fm_opt_def"); });
const labelText = computed(() => {
  void props.lang;
  const v = props.value;
  if (!v) return props.allLabel || props.t("common.fm_all");
  const hit = props.options.find((it) => it.value === v);
  return hit?.display || hit?.label || v;
});
const computedAria = computed(() => {
  void props.lang;
  return props.ariaLabel || (props.prefix ? props.t("common.fm_aria_p", { p: props.prefix }) : props.t("common.fm_aria"));
});
const tipText = computed(() => {
  void props.lang;
  return props.open ? undefined : props.prefix ? `${props.prefix}${sep.value}${labelText.value}` : labelText.value;
});

const visibleOptions = computed(() => {
  const q = query.value.trim().toLowerCase();
  if (!showSearch.value || !q) return props.options;
  return props.options.filter((it) => (it.search ?? `${it.label} ${it.value}`).toLowerCase().includes(q));
});

const focusTrigger = () => nextTick(() => btnRef.value?.focus({ preventScroll: true }));
const optBtns = () => [...(listRef.value?.querySelectorAll<HTMLButtonElement>("[data-fmopt]:not([disabled])") ?? [])];
const closeMenu = (refocus: boolean) => { props.onClose?.(refocus); if (refocus) focusTrigger(); };
const onPick = (item: FilterMenuOption) => { if (!item.disabled) { props.onSelect?.(item.value); closeMenu(true); } };
const onTriggerKey = (ev: KeyboardEvent) => { if (ev.key === "Escape" && props.open) { ev.preventDefault(); ev.stopPropagation(); closeMenu(true); } };

function onPanelKey(ev: KeyboardEvent): void {
  const target = ev.target as HTMLElement | null;
  if (ev.key === "Escape") {
    ev.preventDefault();
    ev.stopPropagation();
    closeMenu(true);
    return;
  }
  if (ev.key === "Enter" && !ev.isComposing && target === searchRef.value) {
    const first = visibleOptions.value.find((it) => !it.disabled);
    if (first) {
      ev.preventDefault();
      onPick(first);
    }
    return;
  }
  const btns = optBtns();
  if (!btns.length) return;
  const idx = target ? btns.indexOf(target as HTMLButtonElement) : -1;
  const next =
    ev.key === "ArrowDown" ? (idx < 0 ? 0 : idx + 1)
    : ev.key === "ArrowUp" ? (idx < 0 ? btns.length - 1 : idx - 1)
    : ev.key === "Home" ? 0
    : ev.key === "End" ? btns.length - 1
    : -1;
  if (next >= 0) {
    ev.preventDefault();
    btns[((next % btns.length) + btns.length) % btns.length]?.focus({ preventScroll: true });
  }
}

function onDocDown(ev: Event): void {
  if (props.open && !rootRef.value?.contains(ev.target as Node | null)) props.onClose?.(false);
}

watch(
  () => props.open,
  (isOpen) => {
    (isOpen ? document.addEventListener : document.removeEventListener).call(document, "pointerdown", onDocDown, true);
    if (!isOpen) return;
    props.onHideTip?.();
    query.value = "";
    nextTick(() => {
      props.onFitPops?.();
      const el = showSearch.value
        ? searchRef.value
        : (listRef.value?.querySelector<HTMLButtonElement>(".fm-opt.on:not([disabled])") ?? optBtns()[0]);
      el?.focus({ preventScroll: true });
    });
  },
  { immediate: true },
);

watch(query, () => {
  if (props.open) nextTick(() => props.onFitPops?.());
});

onBeforeUnmount(() => document.removeEventListener("pointerdown", onDocDown, true));
</script>

<template>
  <div ref="rootRef" class="popw pop-l fmw" :class="wrapCls">
    <button
      :id="btnId"
      ref="btnRef"
      type="button"
      class="btn fm-btn"
      :class="[{ on: active }, btnCls]"
      :data-fmenu="menuKey"
      :data-lg-dim="dimAttr || undefined"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :aria-controls="panelId"
      :aria-label="computedAria"
      :data-tip="tipText"
      @click.stop="onHideTip?.(); onToggle?.(menuKey)"
      @keydown="onTriggerKey"
    >
      <span v-if="prefix" class="fm-pre">{{ prefix }}{{ sep }}</span>
      <span class="fm-val">{{ labelText }}</span>
      <span class="pm-caret" aria-hidden="true">{{ open ? "▴" : "▾" }}</span>
    </button>
    <div
      v-if="open"
      :id="panelId"
      class="pop pop-menu fm-pop"
      :class="popCls"
      :data-fmpop="menuKey"
      role="dialog"
      :aria-label="computedAria"
      @keydown="onPanelKey"
    >
      <div v-if="showSearch" class="fm-qwrap">
        <input
          ref="searchRef"
          type="search"
          class="fm-q"
          :data-fmq="menuKey"
          :value="query"
          :placeholder="searchPlaceholder || t('common.fm_search_ph', { p: searchTarget })"
          :aria-label="t('common.fm_search_aria', { p: searchTarget })"
          autocomplete="off"
          @input.stop="query = ($event.target as HTMLInputElement).value"
        />
      </div>
      <div ref="listRef" class="fm-list" role="listbox" :aria-label="computedAria">
        <button
          v-for="item in visibleOptions"
          :key="item.value"
          type="button"
          class="pm-item fm-opt"
          :class="{ on: item.value === value }"
          role="option"
          :aria-selected="item.value === value"
          :data-fmopt="menuKey"
          :data-fmval="item.value"
          :disabled="item.disabled"
          @click.stop="onPick(item)"
        >
          <span class="pm-ck" aria-hidden="true">{{ item.value === value ? "✓" : "" }}</span>
          <span v-if="item.dot" class="dot fm-dot" :style="{ background: item.dot }" />
          <span class="pm-txt"><span class="pm-lbl">{{ item.label }}</span></span>
          <span v-if="item.count != null && item.count !== ''" class="fm-cnt num">{{ item.count }}</span>
        </button>
        <div v-if="!visibleOptions.length" class="fm-empty sm mut">{{ t("common.fm_empty") }}</div>
      </div>
    </div>
  </div>
</template>
