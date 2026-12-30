import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  IslandHandle,
  LabmonV2Registry,
  OverviewHostBridge,
  RecordsFilter,
  RecordsHostContext,
  RecordsPageProps,
} from "../bridge/types";
import RecordsPage from "../pages/records/RecordsPage.vue";

export function mountLog(
  container: HTMLElement,
  bridge: OverviewHostBridge,
  initial: RecordsPageProps,
): IslandHandle<RecordsPageProps> {
  const state = reactive<{
    lang: Language;
    filter: RecordsFilter;
    context: RecordsHostContext;
    reloadToken: number;
  }>({
    lang: initial.lang ?? bridge.lang(),
    filter: initial.filter,
    context: initial.context,
    reloadToken: initial.reloadToken ?? 0,
  });

  const app = createApp({
    name: "LabmonV2LogRoot",
    render() {
      return h(RecordsPage, {
        lang: state.lang,
        filter: state.filter,
        context: state.context,
        bridge,
        reloadToken: state.reloadToken,
      });
    },
  });

  app.mount(container);

  let mounted = true;
  return {
    update(next) {
      if (!mounted) return;
      if (next.lang !== undefined) state.lang = next.lang;
      if (next.filter !== undefined) state.filter = next.filter;
      if (next.context !== undefined) state.context = next.context;
      if (next.reloadToken !== undefined) state.reloadToken = next.reloadToken;
    },
    onLangChange(lang, wantReload) {
      if (!mounted) return;
      state.lang = lang;
      if (wantReload) state.reloadToken += 1;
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
  reg.mountLog = mountLog;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
