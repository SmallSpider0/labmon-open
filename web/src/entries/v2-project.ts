import { createApp, h, reactive } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type {
  IslandHandle,
  LabmonV2Registry,
  ProjectHostBridge,
  ProjectHostContext,
  ProjectPageProps,
} from "../bridge/types";
import ProjectPage from "../pages/project/ProjectPage.vue";

export function mountProject(
  container: HTMLElement,
  bridge: ProjectHostBridge,
  initial: ProjectPageProps,
): IslandHandle<ProjectPageProps> {
  const state = reactive<{ lang: Language; context: ProjectHostContext }>({
    lang: initial.lang ?? bridge.lang(),
    context: initial.context,
  });

  const app = createApp({
    name: "LabmonV2ProjectRoot",
    render() {
      return h(ProjectPage, {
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
  reg.mountProject = mountProject;
  window.__LABMON_V2__ = reg;
  return reg;
}

registerIsland();
