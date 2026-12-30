import {
  Fragment,
  Teleport,
  computed,
  createApp,
  createBlock,
  createCommentVNode,
  createElementBlock,
  createElementVNode,
  createStaticVNode,
  createTextVNode,
  createVNode,
  defineComponent,
  h,
  inject,
  mergeProps,
  nextTick,
  normalizeClass,
  normalizeStyle,
  onBeforeMount,
  onBeforeUnmount,
  onMounted,
  onUnmounted,
  onUpdated,
  openBlock,
  provide,
  reactive,
  ref,
  renderList,
  renderSlot,
  shallowRef,
  toDisplayString,
  toRef,
  toRefs,
  unref,
  watch,
  watchEffect,
  withKeys,
  withModifiers,
} from "vue";
import FilterMenu from "../components/FilterMenu.vue";

const VUE_RUNTIME = {
  Fragment,
  Teleport,
  computed,
  createApp,
  createBlock,
  createCommentVNode,
  createElementBlock,
  createElementVNode,
  createStaticVNode,
  createTextVNode,
  createVNode,
  defineComponent,
  h,
  inject,
  mergeProps,
  nextTick,
  normalizeClass,
  normalizeStyle,
  onBeforeMount,
  onBeforeUnmount,
  onMounted,
  onUnmounted,
  onUpdated,
  openBlock,
  provide,
  reactive,
  ref,
  renderList,
  renderSlot,
  shallowRef,
  toDisplayString,
  toRef,
  toRefs,
  unref,
  watch,
  watchEffect,
  withKeys,
  withModifiers,
};

export type LabmonVueRuntime = typeof VUE_RUNTIME;

export interface LabmonV2SharedRuntime {
  readonly FilterMenu: typeof FilterMenu;
}

declare global {
  interface Window {
    __LABMON_VUE__?: LabmonVueRuntime;
    __LABMON_V2_SHARED__?: LabmonV2SharedRuntime;
  }
}

function registerRuntime(): void {
  if (typeof window === "undefined") return;
  window.__LABMON_VUE__ = VUE_RUNTIME;
  window.__LABMON_V2_SHARED__ = { FilterMenu };
}

registerRuntime();
