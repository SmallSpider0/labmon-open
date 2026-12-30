import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type { IslandHandle, LabmonV2Registry, LogSmokeProps, OverviewHostBridge } from "../bridge/types";
import LogSmokeIsland from "../islands/LogSmokeIsland.vue";

export function mountLogSmoke(
  container: HTMLElement,
  bridge: OverviewHostBridge,
  initial: Partial<LogSmokeProps> = {},
): IslandHandle<LogSmokeProps> {
  const state = reactive<{
    lang: Language;
    title: string | undefined;
    count: number | undefined;
  }>({
    lang: initial.lang ?? bridge.lang(),
    title: initial.title,
    count: initial.count,
  });

  const app = createApp({
    name: "LabmonV2LogSmokeRoot",
    render() {
      return h(LogSmokeIsland, {
        lang: state.lang,
        translate: bridge.t,
        title: state.title,
        count: state.count,
      });
    },
  });

  app.mount(container);

  let mounted = true;
  return {
    update(next) {
      if (!mounted) return;
      if (next.lang !== undefined) state.lang = next.lang;
      if ("title" in next) state.title = next.title;
      if ("count" in next) state.count = next.count;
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
  reg.mountLogSmoke = mountLogSmoke;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
