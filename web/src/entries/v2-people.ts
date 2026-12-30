import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  IslandHandle,
  LabmonV2Registry,
  PeopleHostBridge,
  PeopleHostContext,
  PeoplePageProps,
} from "../bridge/types";
import PeoplePage from "../pages/people/PeoplePage.vue";

export function mountPeople(
  container: HTMLElement,
  bridge: PeopleHostBridge,
  initial: PeoplePageProps,
): IslandHandle<PeoplePageProps> {
  const state = reactive<{ lang: Language; context: PeopleHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });

  const app = createApp({
    name: "LabmonV2PeopleRoot",
    render() {
      return h(PeoplePage, {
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
  reg.mountPeople = mountPeople;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
