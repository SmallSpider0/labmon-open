import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  DiskHostBridge,
  DiskHostContext,
  DiskPageProps,
  IslandHandle,
  LabmonV2Registry,
} from "../bridge/types";
import DiskPage from "../pages/disk/DiskPage.vue";

export function mountDisk(
  container: HTMLElement,
  bridge: DiskHostBridge,
  initial: DiskPageProps,
): IslandHandle<DiskPageProps> {
  const state = reactive<{ lang: Language; context: DiskHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });

  const app = createApp({
    name: "LabmonV2DiskRoot",
    render() {
      return h(DiskPage, {
        lang: state.lang,
        context: state.context,
        bridge,
      });
    },
  });

  app.mount(container);

  let mounted = true;
  return {
    update(next) {
      if (!mounted) return;
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.context !== undefined) state.context = next.context;
    },
    onLangChange(lang) {
      if (!mounted) return;
      state.lang = lang;
    },
    unmount() {
      if (!mounted) return;
      mounted = false;
      app.unmount();
    },
  };
}

function registerIsland(): LabmonV2Registry | null {
  if (typeof window === "undefined") return null;
  const reg: LabmonV2Registry = window.__LABMON_V2__ ?? { version: 1 };
  reg.mountDisk = mountDisk;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
