// 模板注入的全局值。登录页没有快照，项目页没有工作台登记表。
import type {MeResp, OverviewSnap, ProjectSnap} from "./api";

declare global {
  let ME: MeResp | null;
  let D: Partial<Pick<OverviewSnap | ProjectSnap, "generated" | "hosts"> & Pick<OverviewSnap, "regs">>;

  // 工作台脚本提供的自动刷新互斥状态，其他页面由 typeof 守卫。
  const SWB: Map<string, {timer?: number; post?: boolean}>;
  let POP: object | null;
  let DKEY: string | null;
  let MORE: boolean;
  let PROJ_POP: boolean;
  const frameWin: () => Window | null;
  interface Window {
    uiVerSeen?: (version: string) => boolean;
    uiReloadBusy?: () => boolean;
  }
  interface HTMLElement {
    _tlh?: string | null;
  }
}
