import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  ColabHostBridge,
  ColabHostContext,
  ColabPageProps,
  IslandHandle,
  LabmonV2Registry,
} from "../bridge/types";
import ColabPage from "../pages/colab/ColabPage.vue";

export function mountColab(
  container: HTMLElement,
  bridge: ColabHostBridge,
  initial: ColabPageProps,
): IslandHandle<ColabPageProps> {
  const state = reactive<{ lang: Language; context: ColabHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });
  const app = createApp({
    name: "LabmonV2ColabRoot",
    render() {
      return h(ColabPage, { lang: state.lang, context: state.context, bridge });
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
  reg.mountColab = mountColab;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
