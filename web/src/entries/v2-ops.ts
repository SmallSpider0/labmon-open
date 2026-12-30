import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  HostDetailContext,
  HostDetailPageProps,
  HostsHostContext,
  HostsPageProps,
  IslandHandle,
  LabmonV2Registry,
  MeHostContext,
  MePageProps,
  OpsHostBridge,
  PoolHostContext,
  PoolPageProps,
} from "../bridge/types";
import HostDetailPage from "../pages/ops/HostDetailPage.vue";
import HostsPage from "../pages/ops/HostsPage.vue";
import MePage from "../pages/ops/MePage.vue";
import PoolPage from "../pages/ops/PoolPage.vue";

function createOpsHandle<C>(
  updateFn: (next: Partial<{ readonly lang: Language; readonly context: C }>) => void,
  unmountFn: () => void,
): IslandHandle<{ readonly lang: Language; readonly context: C }> {
  let mounted = true;
  return {
    update(next) {
      if (!mounted) return;
      updateFn(next);
    },
    onLangChange(lang) {
      if (!mounted) return;
      updateFn({ lang });
    },
    unmount() {
      if (!mounted) return;
      mounted = false;
      unmountFn();
    },
  };
}

export function mountHosts(
  container: HTMLElement,
  bridge: OpsHostBridge,
  initial: HostsPageProps,
): IslandHandle<HostsPageProps> {
  const state = reactive<{ lang: Language; context: HostsHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });
  const app = createApp({
    name: "LabmonV2HostsRoot",
    render() {
      return h(HostsPage, { lang: state.lang, context: state.context, bridge });
    },
  });
  app.mount(container);
  return createOpsHandle(
    (next) => {
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.context !== undefined) state.context = next.context;
    },
    () => app.unmount(),
  );
}

export function mountHost(
  container: HTMLElement,
  bridge: OpsHostBridge,
  initial: HostDetailPageProps,
): IslandHandle<HostDetailPageProps> {
  const state = reactive<{ lang: Language; context: HostDetailContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });
  const app = createApp({
    name: "LabmonV2HostRoot",
    render() {
      return h(HostDetailPage, { lang: state.lang, context: state.context, bridge });
    },
  });
  app.mount(container);
  return createOpsHandle(
    (next) => {
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.context !== undefined) state.context = next.context;
    },
    () => app.unmount(),
  );
}

export function mountPool(
  container: HTMLElement,
  bridge: OpsHostBridge,
  initial: PoolPageProps,
): IslandHandle<PoolPageProps> {
  const state = reactive<{ lang: Language; context: PoolHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });
  const app = createApp({
    name: "LabmonV2PoolRoot",
    render() {
      return h(PoolPage, { lang: state.lang, context: state.context, bridge });
    },
  });
  app.mount(container);
  return createOpsHandle(
    (next) => {
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.context !== undefined) state.context = next.context;
    },
    () => app.unmount(),
  );
}

export function mountMe(
  container: HTMLElement,
  bridge: OpsHostBridge,
  initial: MePageProps,
): IslandHandle<MePageProps> {
  const state = reactive<{ lang: Language; context: MeHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });
  const app = createApp({
    name: "LabmonV2MeRoot",
    render() {
      return h(MePage, { lang: state.lang, context: state.context, bridge });
    },
  });
  app.mount(container);
  return createOpsHandle(
    (next) => {
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.context !== undefined) state.context = next.context;
    },
    () => app.unmount(),
  );
}

function registerIsland(): LabmonV2Registry | null {
  if (typeof window === "undefined") return null;
  const reg: LabmonV2Registry = window.__LABMON_V2__ ?? { version: 1 };
  reg.mountHosts = mountHosts;
  reg.mountHost = mountHost;
  reg.mountPool = mountPool;
  reg.mountMe = mountMe;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
